package com.mausshot.mirror;

import android.app.Activity;
import org.json.JSONArray;

/** Lite build stub: zero AccessibilityService APIs or references (Play Protect clean). */
public final class ControlBridge {
    private ControlBridge() {}

    public static boolean isSupported() {
        return false;
    }

    public static boolean isConnected() {
        return false;
    }

    public static void openControlSettings(Activity act) {}

    public static void performTap(float x, float y, long ms) {}

    public static void performSwipe(float x1, float y1, float x2, float y2, long ms, JSONArray pts) {}

    public static void performGlobal(String name) {}

    public static void inputText(String text, boolean pasteMode) {}

    public static void performBackspace() {}
}
