package com.mausshot.mirror;

import android.app.Activity;
import android.content.Intent;
import android.provider.Settings;
import android.widget.Toast;
import org.json.JSONArray;

/** Full build bridge backed by MausAccessibilityService. */
public final class ControlBridge {
    private ControlBridge() {}

    public static boolean isSupported() {
        return true;
    }

    public static boolean isConnected() {
        return MausAccessibilityService.isConnected();
    }

    public static void openControlSettings(Activity act) {
        try {
            act.startActivity(new Intent(Settings.ACTION_ACCESSIBILITY_SETTINGS));
        } catch (Throwable t) {
            Toast.makeText(act, "Không mở được cài đặt Trợ năng.", Toast.LENGTH_SHORT).show();
        }
    }

    public static void performTap(float x, float y, long ms) {
        MausAccessibilityService s = MausAccessibilityService.getInstance();
        if (s != null) s.performTap(x, y, ms);
    }

    public static void performSwipe(float x1, float y1, float x2, float y2, long ms, JSONArray pts) {
        MausAccessibilityService s = MausAccessibilityService.getInstance();
        if (s != null) s.performSwipe(x1, y1, x2, y2, ms, pts);
    }

    public static void performGlobal(String name) {
        MausAccessibilityService s = MausAccessibilityService.getInstance();
        if (s != null) s.performGlobal(name);
    }

    public static void inputText(String text, boolean pasteMode) {
        MausAccessibilityService s = MausAccessibilityService.getInstance();
        if (s != null) s.inputText(text, pasteMode);
    }

    public static void performBackspace() {
        MausAccessibilityService s = MausAccessibilityService.getInstance();
        if (s != null) s.performBackspace();
    }
}
