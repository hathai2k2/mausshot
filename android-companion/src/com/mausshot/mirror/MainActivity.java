package com.mausshot.mirror;

import android.app.Activity;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.media.projection.MediaProjectionManager;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.provider.Settings;
import android.text.InputType;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.View;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;
import android.widget.Toast;

import org.json.JSONObject;

import java.net.DatagramPacket;
import java.net.DatagramSocket;
import java.net.InetAddress;
import java.nio.charset.StandardCharsets;

public class MainActivity extends Activity implements ScreenCaptureService.StatusListener {
    private static final int REQ_MEDIA_PROJECTION = 9001;
    private static final int DISCOVERY_PORT = 18925;
    private static final String PREFS = "mausmirror_prefs";

    private final Handler mainHandler = new Handler(Looper.getMainLooper());

    private TextView txtStatusPill;
    private TextView txtPcTitle;
    private TextView txtPcMeta;
    private TextView txtAccBadge;
    private Button btnPrimary;
    private Button btnToggleManual;
    private LinearLayout manualBox;
    private EditText edtHost;
    private EditText edtPort;
    private EditText edtToken;

    private String discoveredHost = "";
    private int discoveredPort = 18924;
    private String discoveredToken = "";
    private int discoveredMaxSize = 1280;
    private String discoveredName = "";

    private int pendingMaxSize = 1280;
    private int pendingBitrate = 3500000;
    private int pendingFps = 30;
    private boolean manualVisible = false;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        buildUi();
        loadSavedPrefs();
        ScreenCaptureService.setStatusListener(this);
        handleIncomingIntent(getIntent());
        discoverLanPc();
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleIncomingIntent(intent);
    }

    @Override
    protected void onResume() {
        super.onResume();
        refreshAccBadge();
        if (!ScreenCaptureService.isStreaming()) {
            discoverLanPc();
        }
    }

    @Override
    protected void onDestroy() {
        ScreenCaptureService.setStatusListener(null);
        super.onDestroy();
    }

    private int dp(int v) {
        return (int) TypedValue.applyDimension(
                TypedValue.COMPLEX_UNIT_DIP, v, getResources().getDisplayMetrics());
    }

    private GradientDrawable roundedBox(int bgColor, int strokeColor, int radiusDp) {
        GradientDrawable gd = new GradientDrawable();
        gd.setColor(bgColor);
        gd.setCornerRadius(dp(radiusDp));
        if (strokeColor != 0) {
            gd.setStroke(dp(1), strokeColor);
        }
        return gd;
    }

    private Button makeBtn(String label, int bgColor, int textColor, int textSp, int padV) {
        Button b = new Button(this);
        b.setText(label);
        b.setAllCaps(false);
        b.setTextColor(textColor);
        b.setTextSize(TypedValue.COMPLEX_UNIT_SP, textSp);
        b.setTypeface(null, Typeface.BOLD);
        b.setBackground(roundedBox(bgColor, 0, 12));
        b.setPadding(dp(14), dp(padV), dp(14), dp(padV));
        return b;
    }

    private EditText makeInput(String hint, int inputType) {
        EditText et = new EditText(this);
        et.setHint(hint);
        et.setHintTextColor(Color.parseColor("#717186"));
        et.setTextColor(Color.WHITE);
        et.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        et.setInputType(inputType);
        et.setSingleLine(true);
        et.setBackground(roundedBox(Color.parseColor("#111118"), Color.parseColor("#353548"), 9));
        et.setPadding(dp(12), dp(10), dp(12), dp(10));
        return et;
    }

    private void buildUi() {
        ScrollView scroll = new ScrollView(this);
        scroll.setBackgroundColor(Color.parseColor("#101017"));
        scroll.setFillViewport(true);

        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setPadding(dp(20), dp(36), dp(20), dp(24));
        scroll.addView(root);

        // Top Bar: App Title + Status Pill
        LinearLayout topRow = new LinearLayout(this);
        topRow.setOrientation(LinearLayout.HORIZONTAL);
        topRow.setGravity(Gravity.CENTER_VERTICAL);

        TextView title = new TextView(this);
        title.setText("MausMirror");
        title.setTextColor(Color.WHITE);
        title.setTextSize(TypedValue.COMPLEX_UNIT_SP, 22);
        title.setTypeface(null, Typeface.BOLD);
        LinearLayout.LayoutParams tLp = new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f);
        topRow.addView(title, tLp);

        txtStatusPill = new TextView(this);
        txtStatusPill.setText("● Sẵn sàng");
        txtStatusPill.setTextColor(Color.parseColor("#C084FC"));
        txtStatusPill.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        txtStatusPill.setTypeface(null, Typeface.BOLD);
        txtStatusPill.setBackground(roundedBox(Color.parseColor("#1D1D2B"), Color.parseColor("#36364D"), 20));
        txtStatusPill.setPadding(dp(12), dp(5), dp(12), dp(5));
        topRow.addView(txtStatusPill);
        root.addView(topRow);

        // Main Hero Card (1-Tap Mirror)
        LinearLayout hero = new LinearLayout(this);
        hero.setOrientation(LinearLayout.VERTICAL);
        hero.setGravity(Gravity.CENTER_HORIZONTAL);
        hero.setBackground(roundedBox(Color.parseColor("#191924"), Color.parseColor("#2F2F44"), 18));
        hero.setPadding(dp(18), dp(22), dp(18), dp(20));
        LinearLayout.LayoutParams heroLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        heroLp.topMargin = dp(20);
        hero.setLayoutParams(heroLp);

        txtPcTitle = new TextView(this);
        txtPcTitle.setText("Đang dò PC trên mạng LAN...");
        txtPcTitle.setTextColor(Color.WHITE);
        txtPcTitle.setTextSize(TypedValue.COMPLEX_UNIT_SP, 16);
        txtPcTitle.setTypeface(null, Typeface.BOLD);
        txtPcTitle.setGravity(Gravity.CENTER);
        hero.addView(txtPcTitle);

        txtPcMeta = new TextView(this);
        txtPcMeta.setText("Mở MausMirror trên PC (cùng mạng Wi-Fi/LAN)");
        txtPcMeta.setTextColor(Color.parseColor("#9CA3AF"));
        txtPcMeta.setTextSize(TypedValue.COMPLEX_UNIT_SP, 12);
        txtPcMeta.setGravity(Gravity.CENTER);
        txtPcMeta.setPadding(0, dp(5), 0, dp(18));
        hero.addView(txtPcMeta);

        btnPrimary = makeBtn("▶  Chiếu màn hình lên PC", Color.parseColor("#9333EA"), Color.WHITE, 16, 15);
        LinearLayout.LayoutParams pBtnLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        btnPrimary.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                if (ScreenCaptureService.isStreaming()) {
                    Intent stop = new Intent(MainActivity.this, ScreenCaptureService.class);
                    stop.setAction(ScreenCaptureService.ACTION_STOP);
                    startService(stop);
                } else {
                    if (!discoveredHost.isEmpty()) {
                        edtHost.setText(discoveredHost);
                        edtPort.setText(String.valueOf(discoveredPort));
                        edtToken.setText(discoveredToken);
                        pendingMaxSize = discoveredMaxSize;
                    }
                    requestProjectionAndStart();
                }
            }
        });
        hero.addView(btnPrimary, pBtnLp);

        // Compact secondary action row: Rescan + Toggle manual IP
        LinearLayout subRow = new LinearLayout(this);
        subRow.setOrientation(LinearLayout.HORIZONTAL);
        LinearLayout.LayoutParams srLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        srLp.topMargin = dp(10);
        subRow.setLayoutParams(srLp);

        Button btnRescan = makeBtn("🔄 Dò lại PC", Color.parseColor("#252536"), Color.parseColor("#E4E4EF"), 13, 10);
        btnRescan.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                discoverLanPc();
            }
        });
        LinearLayout.LayoutParams r1 = new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f);
        r1.rightMargin = dp(8);
        subRow.addView(btnRescan, r1);

        btnToggleManual = makeBtn("⚙ Nhập IP tay", Color.parseColor("#252536"), Color.parseColor("#B4B4C8"), 13, 10);
        btnToggleManual.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                manualVisible = !manualVisible;
                manualBox.setVisibility(manualVisible ? View.VISIBLE : View.GONE);
                btnToggleManual.setText(manualVisible ? "▲ Ẩn nhập tay" : "⚙ Nhập IP tay");
            }
        });
        subRow.addView(btnToggleManual, new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f));
        hero.addView(subRow);
        root.addView(hero);

        // Collapsible Manual Connection Box (Hidden by default!)
        manualBox = new LinearLayout(this);
        manualBox.setOrientation(LinearLayout.VERTICAL);
        manualBox.setBackground(roundedBox(Color.parseColor("#191924"), Color.parseColor("#2E2E42"), 14));
        manualBox.setPadding(dp(14), dp(12), dp(14), dp(14));
        manualBox.setVisibility(View.GONE);
        LinearLayout.LayoutParams mLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        mLp.topMargin = dp(12);
        manualBox.setLayoutParams(mLp);

        LinearLayout ipRow = new LinearLayout(this);
        ipRow.setOrientation(LinearLayout.HORIZONTAL);
        edtHost = makeInput("IP PC (VD: 192.168.100.160)", InputType.TYPE_CLASS_TEXT);
        edtPort = makeInput("18924", InputType.TYPE_CLASS_NUMBER);
        edtPort.setText("18924");
        LinearLayout.LayoutParams hLp = new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1.8f);
        hLp.rightMargin = dp(8);
        LinearLayout.LayoutParams pLp = new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 0.9f);
        ipRow.addView(edtHost, hLp);
        ipRow.addView(edtPort, pLp);
        manualBox.addView(ipRow);

        edtToken = makeInput("Mã phiên (Token)", InputType.TYPE_CLASS_TEXT);
        LinearLayout.LayoutParams tokLp = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        tokLp.topMargin = dp(8);
        manualBox.addView(edtToken, tokLp);
        root.addView(manualBox);

        // Optional Full-Build Control Card (compact)
        if (ControlBridge.isSupported()) {
            LinearLayout accCard = new LinearLayout(this);
            accCard.setOrientation(LinearLayout.VERTICAL);
            accCard.setBackground(roundedBox(Color.parseColor("#191924"), Color.parseColor("#2E2E42"), 14));
            accCard.setPadding(dp(14), dp(12), dp(14), dp(12));
            LinearLayout.LayoutParams accLp = new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
            accLp.topMargin = dp(12);
            accCard.setLayoutParams(accLp);

            txtAccBadge = new TextView(this);
            txtAccBadge.setTextSize(TypedValue.COMPLEX_UNIT_SP, 13);
            txtAccBadge.setTypeface(null, Typeface.BOLD);
            accCard.addView(txtAccBadge);

            LinearLayout accRow = new LinearLayout(this);
            accRow.setOrientation(LinearLayout.HORIZONTAL);
            LinearLayout.LayoutParams arLp = new LinearLayout.LayoutParams(
                    LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
            arLp.topMargin = dp(8);
            accRow.setLayoutParams(arLp);

            Button btnAcc = makeBtn("⚙ Bật điều khiển", Color.parseColor("#28283B"), Color.WHITE, 12, 9);
            btnAcc.setOnClickListener(new View.OnClickListener() {
                @Override
                public void onClick(View v) {
                    ControlBridge.openControlSettings(MainActivity.this);
                }
            });
            LinearLayout.LayoutParams a1 = new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f);
            a1.rightMargin = dp(8);
            accRow.addView(btnAcc, a1);

            Button btnAppInfo = makeBtn("ℹ Cài đặt bị hạn chế", Color.parseColor("#232333"), Color.parseColor("#C4C4D8"), 12, 9);
            btnAppInfo.setOnClickListener(new View.OnClickListener() {
                @Override
                public void onClick(View v) {
                    Intent i = new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS);
                    i.setData(Uri.fromParts("package", getPackageName(), null));
                    startActivity(i);
                }
            });
            accRow.addView(btnAppInfo, new LinearLayout.LayoutParams(0, LinearLayout.LayoutParams.WRAP_CONTENT, 1f));
            accCard.addView(accRow);
            root.addView(accCard);
        }

        // Subtle footer tip
        TextView foot = new TextView(this);
        foot.setText(ControlBridge.isSupported()
                ? "MausMirror Full • Tự ẩn về nền khi bắt đầu chiếu"
                : "MausMirror Lite • Chiếu H.264 + Chụp/Vẽ/Ghim/Quay trên PC");
        foot.setTextColor(Color.parseColor("#6B6B80"));
        foot.setTextSize(TypedValue.COMPLEX_UNIT_SP, 11);
        foot.setGravity(Gravity.CENTER);
        foot.setPadding(0, dp(18), 0, 0);
        root.addView(foot);

        setContentView(scroll);
        refreshAccBadge();
    }

    private void refreshAccBadge() {
        if (txtAccBadge == null) return;
        if (ControlBridge.isConnected()) {
            txtAccBadge.setText("🖱 Điều khiển chuột/phím từ PC: ĐÃ BẬT ✅");
            txtAccBadge.setTextColor(Color.parseColor("#4ADE80"));
        } else {
            txtAccBadge.setText("👁 Điều khiển chuột/phím: CHƯA BẬT (tùy chọn)");
            txtAccBadge.setTextColor(Color.parseColor("#FBBF24"));
        }
    }

    private void loadSavedPrefs() {
        SharedPreferences sp = getSharedPreferences(PREFS, MODE_PRIVATE);
        String h = sp.getString("host", "");
        int p = sp.getInt("port", 18924);
        String t = sp.getString("token", "");
        if (!h.isEmpty()) {
            edtHost.setText(h);
            txtPcTitle.setText("PC gần nhất: " + h);
            txtPcMeta.setText("Đang kiểm tra kết nối LAN...");
        }
        edtPort.setText(String.valueOf(p));
        if (!t.isEmpty()) edtToken.setText(t);
    }

    private void savePrefs(String host, int port, String token) {
        getSharedPreferences(PREFS, MODE_PRIVATE).edit()
                .putString("host", host)
                .putInt("port", port)
                .putString("token", token)
                .apply();
    }

    private void handleIncomingIntent(Intent intent) {
        if (intent == null) return;
        Uri data = intent.getData();
        if (data == null || !"mausmirror".equalsIgnoreCase(data.getScheme())) return;

        String h = data.getQueryParameter("h");
        String p = data.getQueryParameter("p");
        String t = data.getQueryParameter("t");
        String r = data.getQueryParameter("r");
        String b = data.getQueryParameter("b");
        String f = data.getQueryParameter("f");

        if (h != null && !h.trim().isEmpty()) {
            edtHost.setText(h.trim());
            discoveredHost = h.trim();
            txtPcTitle.setText("PC qua mã QR: " + h.trim());
        }
        if (p != null && !p.trim().isEmpty()) {
            edtPort.setText(p.trim());
            try { discoveredPort = Integer.parseInt(p.trim()); } catch (Throwable ignored) {}
        }
        if (t != null && !t.trim().isEmpty()) {
            edtToken.setText(t.trim());
            discoveredToken = t.trim();
        }
        try { if (r != null && !r.isEmpty()) pendingMaxSize = Integer.parseInt(r); } catch (Throwable ignored) {}
        try { if (b != null && !b.isEmpty()) pendingBitrate = Integer.parseInt(b); } catch (Throwable ignored) {}
        try { if (f != null && !f.isEmpty()) pendingFps = Integer.parseInt(f); } catch (Throwable ignored) {}

        if (!ScreenCaptureService.isStreaming() && h != null && !h.trim().isEmpty()) {
            txtPcMeta.setText("Đang mở xác nhận chia sẻ màn hình...");
            mainHandler.postDelayed(new Runnable() {
                @Override
                public void run() {
                    if (!isFinishing() && !ScreenCaptureService.isStreaming()) {
                        requestProjectionAndStart();
                    }
                }
            }, 120L);
        }
    }

    private void discoverLanPc() {
        new Thread(new Runnable() {
            @Override
            public void run() {
                DatagramSocket ds = null;
                try {
                    ds = new DatagramSocket();
                    ds.setBroadcast(true);
                    ds.setSoTimeout(1200);
                    byte[] q = "MAUSMIRROR_DISCOVER".getBytes(StandardCharsets.UTF_8);
                    DatagramPacket req = new DatagramPacket(
                            q, q.length, InetAddress.getByName("255.255.255.255"), DISCOVERY_PORT);
                    ds.send(req);

                    byte[] buf = new byte[1024];
                    DatagramPacket resp = new DatagramPacket(buf, buf.length);
                    ds.receive(resp);
                    String body = new String(resp.getData(), 0, resp.getLength(), StandardCharsets.UTF_8);
                    final JSONObject obj = new JSONObject(body);
                    final String host = obj.optString("host", resp.getAddress().getHostAddress());
                    final int port = obj.optInt("port", 18924);
                    final String token = obj.optString("token", "");
                    final String name = obj.optString("name", host);
                    final int ms = obj.optInt("max_size", 1280);

                    mainHandler.post(new Runnable() {
                        @Override
                        public void run() {
                            discoveredHost = host;
                            discoveredPort = port;
                            discoveredToken = token;
                            discoveredName = name;
                            discoveredMaxSize = ms;
                            edtHost.setText(host);
                            edtPort.setText(String.valueOf(port));
                            edtToken.setText(token);
                            txtPcTitle.setText("🖥 " + name);
                            txtPcMeta.setText("Đã sẵn sàng trên LAN • " + host + ":" + port);
                            if (!ScreenCaptureService.isStreaming()) {
                                btnPrimary.setBackground(roundedBox(Color.parseColor("#16A34A"), 0, 12));
                                btnPrimary.setText("▶  Chiếu ngay lên " + name);
                            }
                        }
                    });
                } catch (Throwable ignored) {
                    mainHandler.post(new Runnable() {
                        @Override
                        public void run() {
                            if (discoveredHost.isEmpty() && edtHost.getText().toString().trim().isEmpty()) {
                                txtPcTitle.setText("Chưa tìm thấy PC trên LAN");
                                txtPcMeta.setText("Hãy mở MausMirror trên PC rồi bấm Dò lại hoặc quét QR");
                            }
                        }
                    });
                } finally {
                    if (ds != null) {
                        try { ds.close(); } catch (Throwable ignored) {}
                    }
                }
            }
        }).start();
    }

    private void requestProjectionAndStart() {
        String host = edtHost.getText().toString().trim();
        if (host.isEmpty()) {
            manualVisible = true;
            manualBox.setVisibility(View.VISIBLE);
            btnToggleManual.setText("▲ Ẩn nhập tay");
            Toast.makeText(this, "Chưa thấy PC — hãy mở MausMirror trên PC hoặc nhập IP.", Toast.LENGTH_SHORT).show();
            return;
        }
        int port = 18924;
        try { port = Integer.parseInt(edtPort.getText().toString().trim()); } catch (Throwable ignored) {}
        String token = edtToken.getText().toString().trim();
        savePrefs(host, port, token);

        MediaProjectionManager mpm =
                (MediaProjectionManager) getSystemService(Context.MEDIA_PROJECTION_SERVICE);
        if (mpm == null) {
            Toast.makeText(this, "Thiết bị không hỗ trợ chia sẻ màn hình.", Toast.LENGTH_SHORT).show();
            return;
        }
        startActivityForResult(mpm.createScreenCaptureIntent(), REQ_MEDIA_PROJECTION);
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (requestCode == REQ_MEDIA_PROJECTION) {
            if (resultCode == RESULT_OK && data != null) {
                String host = edtHost.getText().toString().trim();
                int port = 18924;
                try { port = Integer.parseInt(edtPort.getText().toString().trim()); } catch (Throwable ignored) {}
                String token = edtToken.getText().toString().trim();

                Intent svc = new Intent(this, ScreenCaptureService.class);
                svc.setAction(ScreenCaptureService.ACTION_START);
                svc.putExtra(ScreenCaptureService.EXTRA_RESULT_CODE, resultCode);
                svc.putExtra(ScreenCaptureService.EXTRA_RESULT_DATA, data);
                svc.putExtra(ScreenCaptureService.EXTRA_HOST, host);
                svc.putExtra(ScreenCaptureService.EXTRA_PORT, port);
                svc.putExtra(ScreenCaptureService.EXTRA_TOKEN, token);
                svc.putExtra(ScreenCaptureService.EXTRA_MAX_SIZE, pendingMaxSize);
                svc.putExtra(ScreenCaptureService.EXTRA_BITRATE, pendingBitrate);
                svc.putExtra(ScreenCaptureService.EXTRA_FPS, pendingFps);

                if (Build.VERSION.SDK_INT >= 26) {
                    startForegroundService(svc);
                } else {
                    startService(svc);
                }
                // Always minimize to background right after starting so user lands directly on their phone UI
                moveTaskToBack(true);
            } else {
                Toast.makeText(this, "Đã huỷ chia sẻ màn hình.", Toast.LENGTH_SHORT).show();
            }
        }
    }

    @Override
    public void onStatusChanged(boolean running, String statusText, boolean isError) {
        if (running) {
            txtStatusPill.setText("🟢 Đang chiếu");
            txtStatusPill.setTextColor(Color.parseColor("#4ADE80"));
            txtPcMeta.setText(statusText);
            btnPrimary.setText("⏹  Dừng chiếu màn hình");
            btnPrimary.setBackground(roundedBox(Color.parseColor("#DC2626"), 0, 12));
        } else {
            txtStatusPill.setText(isError ? "⚠ Lỗi kết nối" : "● Sẵn sàng");
            txtStatusPill.setTextColor(Color.parseColor(isError ? "#F87171" : "#C084FC"));
            if (isError) {
                txtPcMeta.setText(statusText);
            }
            if (!discoveredName.isEmpty()) {
                btnPrimary.setText("▶  Chiếu ngay lên " + discoveredName);
                btnPrimary.setBackground(roundedBox(Color.parseColor("#16A34A"), 0, 12));
            } else {
                btnPrimary.setText("▶  Chiếu màn hình lên PC");
                btnPrimary.setBackground(roundedBox(Color.parseColor("#9333EA"), 0, 12));
            }
        }
    }
}
