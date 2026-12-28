package com.mausshot.mirror;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.Context;
import android.content.Intent;
import android.content.pm.ServiceInfo;
import android.graphics.Rect;
import android.hardware.display.DisplayManager;
import android.hardware.display.VirtualDisplay;
import android.media.MediaCodec;
import android.media.MediaCodecInfo;
import android.media.MediaFormat;
import android.media.projection.MediaProjection;
import android.media.projection.MediaProjectionManager;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.util.DisplayMetrics;
import android.view.Display;
import android.view.Surface;
import android.view.WindowManager;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedInputStream;
import java.io.BufferedOutputStream;
import java.io.DataInputStream;
import java.io.DataOutputStream;
import java.io.EOFException;
import java.net.InetSocketAddress;
import java.net.Socket;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;

public class ScreenCaptureService extends Service {
    public static final String ACTION_START = "com.mausshot.mirror.START";
    public static final String ACTION_STOP = "com.mausshot.mirror.STOP";

    public static final String EXTRA_RESULT_CODE = "result_code";
    public static final String EXTRA_RESULT_DATA = "result_data";
    public static final String EXTRA_HOST = "host";
    public static final String EXTRA_PORT = "port";
    public static final String EXTRA_TOKEN = "token";
    public static final String EXTRA_MAX_SIZE = "max_size";
    public static final String EXTRA_BITRATE = "bitrate";
    public static final String EXTRA_FPS = "fps";

    private static final String CHANNEL_ID = "mausmirror_stream";
    private static final int NOTIF_ID = 18924;

    private static final byte PKT_HELLO = 0x01;
    private static final byte PKT_META = 0x02;
    private static final byte PKT_H264 = 0x03;
    private static final byte PKT_STATUS = 0x04;
    private static final byte PKT_CMD = 0x10;

    public interface StatusListener {
        void onStatusChanged(boolean running, String statusText, boolean isError);
    }

    private static volatile ScreenCaptureService sActiveService;
    private static volatile StatusListener sListener;
    private static volatile boolean sRunning = false;
    private static volatile String sLastStatus = "Sẵn sàng kết nối";
    private static volatile boolean sLastError = false;

    private final Object sendLock = new Object();
    private final Handler mainHandler = new Handler(Looper.getMainLooper());

    private MediaProjection mediaProjection;
    private MediaProjection.Callback projectionCallback;
    private VirtualDisplay virtualDisplay;
    private MediaCodec codec;
    private Surface inputSurface;

    private Socket socket;
    private DataOutputStream outStream;
    private DataInputStream inStream;

    private Thread encodeThread;
    private Thread cmdThread;
    private volatile boolean stopRequested = false;
    private volatile boolean reconfigureRequested = false;

    private String targetHost = "";
    private int targetPort = 18924;
    private String sessionToken = "";
    private int maxSize = 1280;
    private int bitRate = 3500000;
    private int frameRate = 30;

    private int curOrigW = 1080;
    private int curOrigH = 1920;
    private int curEncW = 720;
    private int curEncH = 1280;
    private int curRot = 0;
    private byte[] lastCsd = null;

    public static void setStatusListener(StatusListener listener) {
        sListener = listener;
        if (listener != null) {
            listener.onStatusChanged(sRunning, sLastStatus, sLastError);
        }
    }

    public static boolean isStreaming() {
        return sRunning;
    }

    public static void notifyAccessibilityChanged(boolean enabled) {
        ScreenCaptureService svc = sActiveService;
        if (svc != null) {
            svc.sendMetaPacketAsync();
        }
    }

    private void emitStatus(final boolean running, final String text, final boolean isError) {
        sRunning = running;
        sLastStatus = text;
        sLastError = isError;
        final StatusListener l = sListener;
        if (l != null) {
            mainHandler.post(new Runnable() {
                @Override
                public void run() {
                    l.onStatusChanged(running, text, isError);
                }
            });
        }
    }

    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        if (intent == null || ACTION_STOP.equals(intent.getAction())) {
            stopStreaming("Đã dừng phản chiếu.");
            stopSelf();
            return START_NOT_STICKY;
        }

        if (ACTION_START.equals(intent.getAction())) {
            // Stop any prior session cleanly before starting a new one
            cleanupResourcesOnly();

            int resultCode = intent.getIntExtra(EXTRA_RESULT_CODE, 0);
            Intent resultData = intent.getParcelableExtra(EXTRA_RESULT_DATA);
            targetHost = intent.getStringExtra(EXTRA_HOST);
            targetPort = intent.getIntExtra(EXTRA_PORT, 18924);
            sessionToken = intent.getStringExtra(EXTRA_TOKEN);
            maxSize = intent.getIntExtra(EXTRA_MAX_SIZE, 1280);
            bitRate = intent.getIntExtra(EXTRA_BITRATE, 3500000);
            frameRate = intent.getIntExtra(EXTRA_FPS, 30);

            if (targetHost == null) targetHost = "";
            if (sessionToken == null) sessionToken = "";

            // Android 14+: MUST call startForeground(FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION)
            // BEFORE calling MediaProjectionManager.getMediaProjection().
            Notification notif = buildNotification("Đang kết nối tới " + targetHost + "...");
            try {
                if (Build.VERSION.SDK_INT >= 29) {
                    startForeground(
                            NOTIF_ID,
                            notif,
                            ServiceInfo.FOREGROUND_SERVICE_TYPE_MEDIA_PROJECTION
                    );
                } else {
                    startForeground(NOTIF_ID, notif);
                }
            } catch (Throwable t) {
                emitStatus(false, "Lỗi khởi tạo dịch vụ nền: " + t.getMessage(), true);
                stopSelf();
                return START_NOT_STICKY;
            }

            if (resultData == null || targetHost.isEmpty()) {
                emitStatus(false, "Thiếu thông tin kết nối hoặc quyền quay màn hình.", true);
                stopSelf();
                return START_NOT_STICKY;
            }

            MediaProjectionManager mpm =
                    (MediaProjectionManager) getSystemService(Context.MEDIA_PROJECTION_SERVICE);
            if (mpm == null) {
                emitStatus(false, "Thiết bị không hỗ trợ MediaProjection.", true);
                stopSelf();
                return START_NOT_STICKY;
            }

            try {
                mediaProjection = mpm.getMediaProjection(resultCode, resultData);
            } catch (Throwable t) {
                emitStatus(false, "Không lấy được quyền quay màn hình: " + t.getMessage(), true);
                stopSelf();
                return START_NOT_STICKY;
            }

            if (mediaProjection == null) {
                emitStatus(false, "Quyền quay màn hình bị từ chối.", true);
                stopSelf();
                return START_NOT_STICKY;
            }

            // Android 14+: MUST register callback BEFORE createVirtualDisplay()
            projectionCallback = new MediaProjection.Callback() {
                @Override
                public void onStop() {
                    stopStreaming("Android đã dừng phiên chia sẻ màn hình.");
                    stopSelf();
                }
            };
            mediaProjection.registerCallback(projectionCallback, mainHandler);

            sActiveService = this;
            stopRequested = false;
            reconfigureRequested = false;
            emitStatus(true, "Đang kết nối tới PC (" + targetHost + ":" + targetPort + ")...", false);

            encodeThread = new Thread(new Runnable() {
                @Override
                public void run() {
                    runStreamLoop();
                }
            }, "MausMirror-Stream");
            encodeThread.start();
        }

        return START_NOT_STICKY;
    }

    private Notification buildNotification(String text) {
        NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        if (Build.VERSION.SDK_INT >= 26 && nm != null) {
            NotificationChannel ch = new NotificationChannel(
                    CHANNEL_ID,
                    "MausMirror Phản chiếu màn hình",
                    NotificationManager.IMPORTANCE_LOW
            );
            ch.setSound(null, null);
            nm.createNotificationChannel(ch);
        }

        Intent openIntent = new Intent(this, MainActivity.class);
        openIntent.addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP);
        int piFlags = PendingIntent.FLAG_UPDATE_CURRENT
                | (Build.VERSION.SDK_INT >= 23 ? PendingIntent.FLAG_IMMUTABLE : 0);
        PendingIntent openPi = PendingIntent.getActivity(this, 1, openIntent, piFlags);

        Intent stopIntent = new Intent(this, ScreenCaptureService.class);
        stopIntent.setAction(ACTION_STOP);
        PendingIntent stopPi = PendingIntent.getService(this, 2, stopIntent, piFlags);

        Notification.Builder nb = (Build.VERSION.SDK_INT >= 26)
                ? new Notification.Builder(this, CHANNEL_ID)
                : new Notification.Builder(this);

        nb.setContentTitle("MausMirror đang chiếu màn hình")
                .setContentText(text)
                .setSmallIcon(android.R.drawable.ic_menu_camera)
                .setOngoing(true)
                .setContentIntent(openPi)
                .addAction(new Notification.Action.Builder(
                        android.R.drawable.ic_menu_close_clear_cancel,
                        "Dừng chiếu",
                        stopPi
                ).build());
        return nb.build();
    }

    private void updateNotification(String text) {
        NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm != null) {
            try {
                nm.notify(NOTIF_ID, buildNotification(text));
            } catch (Throwable ignored) {
            }
        }
    }

    private int[] readDisplayGeometry() {
        WindowManager wm = (WindowManager) getSystemService(Context.WINDOW_SERVICE);
        int w = 1080;
        int h = 1920;
        int density = 320;
        int rot = 0;
        if (wm != null) {
            Display d = wm.getDefaultDisplay();
            if (d != null) {
                rot = d.getRotation();
            }
            if (Build.VERSION.SDK_INT >= 30) {
                Rect b = wm.getCurrentWindowMetrics().getBounds();
                w = Math.max(16, b.width());
                h = Math.max(16, b.height());
                density = getResources().getDisplayMetrics().densityDpi;
            } else if (d != null) {
                DisplayMetrics dm = new DisplayMetrics();
                d.getRealMetrics(dm);
                w = Math.max(16, dm.widthPixels);
                h = Math.max(16, dm.heightPixels);
                density = dm.densityDpi;
            }
        }
        return new int[] { w, h, Math.max(120, density), rot };
    }

    private int[] computeEncodedSize(int origW, int origH) {
        int ew = origW;
        int eh = origH;
        int longSide = Math.max(origW, origH);
        if (maxSize > 0 && longSide > maxSize) {
            double scale = (double) maxSize / (double) longSide;
            ew = (int) Math.round(origW * scale);
            eh = (int) Math.round(origH * scale);
        }
        // Align down to multiple of 16 for universal hardware H.264 encoder compatibility
        ew = Math.max(64, (ew / 16) * 16);
        eh = Math.max(64, (eh / 16) * 16);
        return new int[] { ew, eh };
    }

    private void sendPacket(byte type, byte[] payload) throws Exception {
        synchronized (sendLock) {
            if (outStream == null) return;
            outStream.writeByte(type);
            outStream.writeInt(payload.length);
            if (payload.length > 0) {
                outStream.write(payload);
            }
            outStream.flush();
        }
    }

    private void sendJsonPacket(byte type, JSONObject obj) throws Exception {
        byte[] data = obj.toString().getBytes(StandardCharsets.UTF_8);
        sendPacket(type, data);
    }

    private void sendMetaPacketAsync() {
        new Thread(new Runnable() {
            @Override
            public void run() {
                try {
                    JSONObject meta = new JSONObject();
                    meta.put("w", curEncW);
                    meta.put("h", curEncH);
                    meta.put("orig_w", curOrigW);
                    meta.put("orig_h", curOrigH);
                    meta.put("rot", curRot);
                    meta.put("acc", ControlBridge.isConnected());
                    sendJsonPacket(PKT_META, meta);
                } catch (Throwable ignored) {
                }
            }
        }).start();
    }

    private void startEncoderAndVirtualDisplay(int encW, int encH, int density) throws Exception {
        releaseEncoderOnly();

        MediaFormat fmt = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, encW, encH);
        fmt.setInteger(MediaFormat.KEY_COLOR_FORMAT, MediaCodecInfo.CodecCapabilities.COLOR_FormatSurface);
        fmt.setInteger(MediaFormat.KEY_BIT_RATE, bitRate);
        fmt.setInteger(MediaFormat.KEY_FRAME_RATE, frameRate);
        fmt.setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 1);
        fmt.setLong(MediaFormat.KEY_REPEAT_PREVIOUS_FRAME_AFTER, 100000L); // 100ms repeat for crisp static UI
        if (Build.VERSION.SDK_INT >= 30) {
            try {
                fmt.setInteger(MediaFormat.KEY_LOW_LATENCY, 1);
            } catch (Throwable ignored) {
            }
        }

        codec = MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC);
        codec.configure(fmt, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE);
        inputSurface = codec.createInputSurface();
        codec.start();

        virtualDisplay = mediaProjection.createVirtualDisplay(
                "MausMirrorDisplay",
                encW,
                encH,
                density,
                DisplayManager.VIRTUAL_DISPLAY_FLAG_AUTO_MIRROR,
                inputSurface,
                null,
                null
        );
    }

    private void releaseEncoderOnly() {
        if (virtualDisplay != null) {
            try {
                virtualDisplay.release();
            } catch (Throwable ignored) {
            }
            virtualDisplay = null;
        }
        if (codec != null) {
            try {
                codec.stop();
            } catch (Throwable ignored) {
            }
            try {
                codec.release();
            } catch (Throwable ignored) {
            }
            codec = null;
        }
        if (inputSurface != null) {
            try {
                inputSurface.release();
            } catch (Throwable ignored) {
            }
            inputSurface = null;
        }
    }

    private void runStreamLoop() {
        try {
            socket = new Socket();
            socket.connect(new InetSocketAddress(targetHost, targetPort), 6000);
            socket.setTcpNoDelay(true);
            socket.setSendBufferSize(256 * 1024);

            outStream = new DataOutputStream(new BufferedOutputStream(socket.getOutputStream(), 65536));
            inStream = new DataInputStream(new BufferedInputStream(socket.getInputStream()));

            int[] geom = readDisplayGeometry();
            curOrigW = geom[0];
            curOrigH = geom[1];
            int density = geom[2];
            curRot = geom[3];
            int[] enc = computeEncodedSize(curOrigW, curOrigH);
            curEncW = enc[0];
            curEncH = enc[1];

            JSONObject hello = new JSONObject();
            hello.put("token", sessionToken);
            hello.put("model", Build.MODEL != null ? Build.MODEL : "Android");
            hello.put("brand", Build.BRAND != null ? Build.BRAND : "");
            hello.put("android", Build.VERSION.RELEASE != null ? Build.VERSION.RELEASE : "");
            hello.put("orig_w", curOrigW);
            hello.put("orig_h", curOrigH);
            hello.put("w", curEncW);
            hello.put("h", curEncH);
            hello.put("rot", curRot);
            hello.put("acc_cap", ControlBridge.isSupported());
            hello.put("acc", ControlBridge.isConnected());
            sendJsonPacket(PKT_HELLO, hello);

            startEncoderAndVirtualDisplay(curEncW, curEncH, density);

            cmdThread = new Thread(new Runnable() {
                @Override
                public void run() {
                    runCommandLoop();
                }
            }, "MausMirror-Cmd");
            cmdThread.start();

            emitStatus(true, "Đang chiếu lên PC (" + targetHost + ") • " + curEncW + "×" + curEncH, false);
            updateNotification("Đang chiếu (" + curEncW + "×" + curEncH + ") tới " + targetHost);

            MediaCodec.BufferInfo info = new MediaCodec.BufferInfo();
            long lastGeomCheck = System.currentTimeMillis();
            boolean sentCsdOnce = false;

            while (!stopRequested) {
                long now = System.currentTimeMillis();
                if (now - lastGeomCheck >= 450L) {
                    lastGeomCheck = now;
                    int[] ng = readDisplayGeometry();
                    if (ng[0] != curOrigW || ng[1] != curOrigH || ng[3] != curRot) {
                        curOrigW = ng[0];
                        curOrigH = ng[1];
                        density = ng[2];
                        curRot = ng[3];
                        int[] nenc = computeEncodedSize(curOrigW, curOrigH);
                        curEncW = nenc[0];
                        curEncH = nenc[1];
                        reconfigureRequested = true;
                    }
                }

                if (reconfigureRequested) {
                    reconfigureRequested = false;
                    lastCsd = null;
                    sentCsdOnce = false;
                    JSONObject meta = new JSONObject();
                    meta.put("w", curEncW);
                    meta.put("h", curEncH);
                    meta.put("orig_w", curOrigW);
                    meta.put("orig_h", curOrigH);
                    meta.put("rot", curRot);
                    meta.put("acc", ControlBridge.isConnected());
                    sendJsonPacket(PKT_META, meta);
                    startEncoderAndVirtualDisplay(curEncW, curEncH, density);
                    emitStatus(true, "Đang chiếu lên PC (" + targetHost + ") • " + curEncW + "×" + curEncH, false);
                    continue;
                }

                MediaCodec localCodec = codec;
                if (localCodec == null) break;

                int outIdx = localCodec.dequeueOutputBuffer(info, 25000L);
                if (outIdx >= 0) {
                    try {
                        ByteBuffer buf = localCodec.getOutputBuffer(outIdx);
                        if (buf != null && info.size > 0) {
                            buf.position(info.offset);
                            buf.limit(info.offset + info.size);
                            byte[] chunk = new byte[info.size];
                            buf.get(chunk);

                            boolean isConfig = (info.flags & MediaCodec.BUFFER_FLAG_CODEC_CONFIG) != 0;
                            boolean isKey = (info.flags & MediaCodec.BUFFER_FLAG_KEY_FRAME) != 0;

                            if (isConfig) {
                                lastCsd = chunk;
                                sendPacket(PKT_H264, chunk);
                                sentCsdOnce = true;
                            } else {
                                if (isKey && lastCsd != null && !sentCsdOnce) {
                                    sendPacket(PKT_H264, lastCsd);
                                    sentCsdOnce = true;
                                }
                                sendPacket(PKT_H264, chunk);
                            }
                        }
                    } finally {
                        localCodec.releaseOutputBuffer(outIdx, false);
                    }
                }
            }
        } catch (Throwable t) {
            if (!stopRequested) {
                emitStatus(false, "Mất kết nối tới PC: " + t.getMessage(), true);
            }
        } finally {
            boolean wasRequested = stopRequested;
            cleanupResourcesOnly();
            if (wasRequested) {
                emitStatus(false, "Đã dừng phản chiếu.", false);
            }
            stopSelf();
        }
    }

    private void runCommandLoop() {
        try {
            while (!stopRequested && inStream != null) {
                byte type = inStream.readByte();
                int len = inStream.readInt();
                if (len < 0 || len > 1024 * 1024) break;
                byte[] buf = new byte[len];
                if (len > 0) {
                    inStream.readFully(buf);
                }
                if (type == PKT_CMD) {
                    handleCommand(new String(buf, StandardCharsets.UTF_8));
                }
            }
        } catch (EOFException eof) {
            if (!stopRequested) {
                stopRequested = true;
                emitStatus(false, "PC đã đóng cửa sổ phản chiếu.", false);
            }
        } catch (Throwable ignored) {
            if (!stopRequested) {
                stopRequested = true;
            }
        }
    }

    private void handleCommand(String jsonStr) {
        try {
            JSONObject obj = new JSONObject(jsonStr);
            String op = obj.optString("op", "");

            if ("stop".equals(op)) {
                stopRequested = true;
                return;
            }
            if ("ping".equals(op)) {
                JSONObject pong = new JSONObject();
                pong.put("acc", ControlBridge.isConnected());
                sendJsonPacket(PKT_STATUS, pong);
                return;
            }
            if ("keyframe".equals(op)) {
                MediaCodec c = codec;
                if (c != null) {
                    Bundle b = new Bundle();
                    b.putInt(MediaCodec.PARAMETER_KEY_REQUEST_SYNC_FRAME, 0);
                    try {
                        c.setParameters(b);
                    } catch (Throwable ignored) {
                    }
                }
                if (lastCsd != null) {
                    try {
                        sendPacket(PKT_H264, lastCsd);
                    } catch (Throwable ignored) {
                    }
                }
                return;
            }

            if (!ControlBridge.isConnected()) {
                return;
            }

            if ("tap".equals(op)) {
                float x = (float) obj.optDouble("x", 0.5);
                float y = (float) obj.optDouble("y", 0.5);
                long ms = obj.optLong("ms", 45L);
                ControlBridge.performTap(x, y, ms);
            } else if ("swipe".equals(op)) {
                float x1 = (float) obj.optDouble("x1", 0.5);
                float y1 = (float) obj.optDouble("y1", 0.5);
                float x2 = (float) obj.optDouble("x2", 0.5);
                float y2 = (float) obj.optDouble("y2", 0.5);
                long ms = obj.optLong("ms", 200L);
                JSONArray pts = obj.optJSONArray("pts");
                ControlBridge.performSwipe(x1, y1, x2, y2, ms, pts);
            } else if ("key".equals(op)) {
                ControlBridge.performGlobal(obj.optString("name", ""));
            } else if ("text".equals(op)) {
                ControlBridge.inputText(obj.optString("text", ""), obj.optBoolean("paste", false));
            } else if ("backspace".equals(op)) {
                ControlBridge.performBackspace();
            }
        } catch (Throwable ignored) {
        }
    }

    private void stopStreaming(String statusMsg) {
        stopRequested = true;
        cleanupResourcesOnly();
        emitStatus(false, statusMsg, false);
    }

    private void cleanupResourcesOnly() {
        stopRequested = true;
        if (sActiveService == this) {
            sActiveService = null;
        }
        releaseEncoderOnly();
        if (mediaProjection != null) {
            try {
                if (projectionCallback != null) {
                    mediaProjection.unregisterCallback(projectionCallback);
                }
            } catch (Throwable ignored) {
            }
            try {
                mediaProjection.stop();
            } catch (Throwable ignored) {
            }
            mediaProjection = null;
            projectionCallback = null;
        }
        if (socket != null) {
            try {
                socket.close();
            } catch (Throwable ignored) {
            }
            socket = null;
        }
        synchronized (sendLock) {
            outStream = null;
        }
        inStream = null;
    }

    @Override
    public void onDestroy() {
        cleanupResourcesOnly();
        sRunning = false;
        super.onDestroy();
    }
}
