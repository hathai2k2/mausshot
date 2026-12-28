package com.mausshot.mirror;

import android.accessibilityservice.AccessibilityService;
import android.accessibilityservice.GestureDescription;
import android.content.ClipData;
import android.content.ClipboardManager;
import android.content.Context;
import android.graphics.Path;
import android.graphics.Rect;
import android.os.Build;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.util.DisplayMetrics;
import android.view.Display;
import android.view.WindowManager;
import android.view.accessibility.AccessibilityEvent;
import android.view.accessibility.AccessibilityNodeInfo;

import org.json.JSONArray;

public class MausAccessibilityService extends AccessibilityService {
    private static volatile MausAccessibilityService sInstance;
    private final Handler mainHandler = new Handler(Looper.getMainLooper());

    public static MausAccessibilityService getInstance() {
        return sInstance;
    }

    public static boolean isConnected() {
        return sInstance != null;
    }

    @Override
    protected void onServiceConnected() {
        super.onServiceConnected();
        sInstance = this;
        ScreenCaptureService.notifyAccessibilityChanged(true);
    }

    @Override
    public void onAccessibilityEvent(AccessibilityEvent event) {
        // No-op: we only query active input node when PC sends text/backspace.
    }

    @Override
    public void onInterrupt() {
        // No-op
    }

    @Override
    public void onDestroy() {
        sInstance = null;
        ScreenCaptureService.notifyAccessibilityChanged(false);
        super.onDestroy();
    }

    private int[] getScreenSize() {
        WindowManager wm = (WindowManager) getSystemService(Context.WINDOW_SERVICE);
        if (wm != null) {
            if (Build.VERSION.SDK_INT >= 30) {
                Rect bounds = wm.getCurrentWindowMetrics().getBounds();
                return new int[] { Math.max(1, bounds.width()), Math.max(1, bounds.height()) };
            } else {
                DisplayMetrics dm = new DisplayMetrics();
                Display d = wm.getDefaultDisplay();
                if (d != null) {
                    d.getRealMetrics(dm);
                    return new int[] { Math.max(1, dm.widthPixels), Math.max(1, dm.heightPixels) };
                }
            }
        }
        return new int[] { 1080, 1920 };
    }

    private static float clamp(float v, float lo, float hi) {
        return Math.max(lo, Math.min(hi, v));
    }

    public void performTap(final float nx, final float ny, final long durationMs) {
        mainHandler.post(new Runnable() {
            @Override
            public void run() {
                int[] sz = getScreenSize();
                float x = clamp(nx * sz[0], 1f, sz[0] - 2f);
                float y = clamp(ny * sz[1], 1f, sz[1] - 2f);
                Path p = new Path();
                p.moveTo(x, y);
                p.lineTo(x + 0.5f, y + 0.5f);
                long dur = Math.max(25L, Math.min(2500L, durationMs));
                GestureDescription.StrokeDescription stroke =
                        new GestureDescription.StrokeDescription(p, 0L, dur);
                GestureDescription.Builder b = new GestureDescription.Builder();
                b.addStroke(stroke);
                dispatchGesture(b.build(), null, null);
            }
        });
    }

    public void performSwipe(
            final float nx1,
            final float ny1,
            final float nx2,
            final float ny2,
            final long durationMs,
            final JSONArray points
    ) {
        mainHandler.post(new Runnable() {
            @Override
            public void run() {
                int[] sz = getScreenSize();
                Path p = new Path();
                if (points != null && points.length() >= 2) {
                    for (int i = 0; i < points.length(); i++) {
                        JSONArray pt = points.optJSONArray(i);
                        if (pt == null || pt.length() < 2) continue;
                        float px = clamp((float) pt.optDouble(0, 0.5) * sz[0], 1f, sz[0] - 2f);
                        float py = clamp((float) pt.optDouble(1, 0.5) * sz[1], 1f, sz[1] - 2f);
                        if (i == 0) {
                            p.moveTo(px, py);
                        } else {
                            p.lineTo(px, py);
                        }
                    }
                } else {
                    float x1 = clamp(nx1 * sz[0], 1f, sz[0] - 2f);
                    float y1 = clamp(ny1 * sz[1], 1f, sz[1] - 2f);
                    float x2 = clamp(nx2 * sz[0], 1f, sz[0] - 2f);
                    float y2 = clamp(ny2 * sz[1], 1f, sz[1] - 2f);
                    p.moveTo(x1, y1);
                    p.lineTo(x2, y2);
                }
                long dur = Math.max(55L, Math.min(2500L, durationMs));
                GestureDescription.StrokeDescription stroke =
                        new GestureDescription.StrokeDescription(p, 0L, dur);
                GestureDescription.Builder b = new GestureDescription.Builder();
                b.addStroke(stroke);
                dispatchGesture(b.build(), null, null);
            }
        });
    }

    public void performGlobal(final String name) {
        mainHandler.post(new Runnable() {
            @Override
            public void run() {
                if ("back".equals(name)) {
                    performGlobalAction(GLOBAL_ACTION_BACK);
                } else if ("home".equals(name)) {
                    performGlobalAction(GLOBAL_ACTION_HOME);
                } else if ("recents".equals(name)) {
                    performGlobalAction(GLOBAL_ACTION_RECENTS);
                } else if ("notifications".equals(name)) {
                    performGlobalAction(GLOBAL_ACTION_NOTIFICATIONS);
                } else if ("quick_settings".equals(name)) {
                    performGlobalAction(GLOBAL_ACTION_QUICK_SETTINGS);
                } else if ("lock".equals(name) && Build.VERSION.SDK_INT >= 28) {
                    performGlobalAction(GLOBAL_ACTION_LOCK_SCREEN);
                } else if ("power".equals(name)) {
                    performGlobalAction(GLOBAL_ACTION_POWER_DIALOG);
                }
            }
        });
    }

    private AccessibilityNodeInfo findEditableFocus() {
        AccessibilityNodeInfo focus = findFocus(AccessibilityNodeInfo.FOCUS_INPUT);
        if (focus != null && focus.isEditable()) {
            return focus;
        }
        AccessibilityNodeInfo root = getRootInActiveWindow();
        if (root != null) {
            return findEditableRecursive(root);
        }
        return focus;
    }

    private AccessibilityNodeInfo findEditableRecursive(AccessibilityNodeInfo node) {
        if (node == null) return null;
        if (node.isEditable() && node.isFocused()) {
            return node;
        }
        for (int i = 0; i < node.getChildCount(); i++) {
            AccessibilityNodeInfo child = node.getChild(i);
            if (child != null) {
                AccessibilityNodeInfo found = findEditableRecursive(child);
                if (found != null) return found;
            }
        }
        return null;
    }

    public void inputText(final String text, final boolean pasteMode) {
        if (text == null || text.isEmpty()) return;
        mainHandler.post(new Runnable() {
            @Override
            public void run() {
                AccessibilityNodeInfo node = findEditableFocus();
                if (node == null) {
                    copyToClipboard(text);
                    return;
                }
                if (pasteMode) {
                    copyToClipboard(text);
                    if (node.performAction(AccessibilityNodeInfo.ACTION_PASTE)) {
                        return;
                    }
                }
                CharSequence cur = node.getText();
                String current = (cur != null) ? cur.toString() : "";
                // Avoid appending to hint text when field reports hint as getText()
                if (Build.VERSION.SDK_INT >= 26) {
                    CharSequence hint = node.getHintText();
                    if (hint != null && current.equals(hint.toString())) {
                        current = "";
                    }
                }
                Bundle args = new Bundle();
                args.putCharSequence(
                        AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE,
                        current + text
                );
                if (!node.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args)) {
                    copyToClipboard(text);
                    node.performAction(AccessibilityNodeInfo.ACTION_PASTE);
                }
            }
        });
    }

    public void performBackspace() {
        mainHandler.post(new Runnable() {
            @Override
            public void run() {
                AccessibilityNodeInfo node = findEditableFocus();
                if (node == null) return;
                CharSequence cur = node.getText();
                if (cur == null || cur.length() == 0) return;
                String s = cur.toString();
                Bundle args = new Bundle();
                args.putCharSequence(
                        AccessibilityNodeInfo.ACTION_ARGUMENT_SET_TEXT_CHARSEQUENCE,
                        s.substring(0, s.length() - 1)
                );
                node.performAction(AccessibilityNodeInfo.ACTION_SET_TEXT, args);
            }
        });
    }

    private void copyToClipboard(String text) {
        ClipboardManager cm = (ClipboardManager) getSystemService(Context.CLIPBOARD_SERVICE);
        if (cm != null) {
            cm.setPrimaryClip(ClipData.newPlainText("MausMirror", text));
        }
    }
}
