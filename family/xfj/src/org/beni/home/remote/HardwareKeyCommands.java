package org.beni.home.remote;

/** Interprets the two physical buttons while the remote has focus. */
final class HardwareKeyCommands {
    interface Actions {
        void shutter();
        boolean startVoice();
        void stopVoice();
        void cancelVoice();
    }

    private final Actions actions;
    private long pressedAt = -1;
    private boolean camera;
    private int deviceId;
    private boolean voiceActive;

    HardwareKeyCommands(Actions actions) {
        this.actions = actions;
    }

    boolean press(boolean camera, int device, long time) {
        if (pressedAt >= 0) return false;
        this.camera = camera;
        deviceId = device;
        pressedAt = time;
        return true;
    }

    void voiceHeld(long time) {
        if (!camera && pressedAt >= 0 && !voiceActive && time - pressedAt >= HardwareKeyTrial.LONG_MIN_MS) {
            voiceActive = actions.startVoice();
        }
    }

    boolean release(boolean camera, int device, long time, boolean cancelled) {
        if (pressedAt < 0 || this.camera != camera || deviceId != device) return false;
        long duration = time - pressedAt;
        if (cancelled) {
            cancel();
            return true;
        }
        pressedAt = -1;
        if (voiceActive) {
            voiceActive = false;
            actions.stopVoice();
        }
        if (camera && duration >= 0 && duration <= HardwareKeyTrial.SHORT_MAX_MS) actions.shutter();
        return true;
    }

    void cancel() {
        pressedAt = -1;
        if (voiceActive) {
            voiceActive = false;
            actions.cancelVoice();
        }
    }
}
