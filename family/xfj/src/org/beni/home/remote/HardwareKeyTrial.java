package org.beni.home.remote;

/** Reports foreground Android key events without sending a robot command. */
final class HardwareKeyTrial {
    static final long SHORT_MAX_MS = 400;
    static final long LONG_MIN_MS = 550;
    private boolean camera;
    private long pressedAt = -1;
    private int keyCode, scanCode, deviceId;

    void select(boolean camera) {
        this.camera = camera;
        cancel();
    }

    void press(int code, int scan, int device, long time) {
        if (pressedAt >= 0) return;
        keyCode = code;
        scanCode = scan;
        deviceId = device;
        pressedAt = time;
    }

    void cancel() { pressedAt = -1; }

    String release(int code, int scan, int device, long time, boolean cancelled) {
        if (pressedAt < 0 || code != keyCode || scan != scanCode || device != deviceId) return null;
        long duration = time - pressedAt;
        cancel();
        if (cancelled || duration < 0) return null;
        String action = camera ? (duration <= SHORT_MAX_MS ? "识别为拍照键短按" : "未达到短按条件")
                               : (duration >= LONG_MIN_MS ? "识别为语音键长按" : "未达到长按条件");
        return action + "\n按键 " + code + " · 扫描码 " + scan + " · " + duration + " ms";
    }
}
