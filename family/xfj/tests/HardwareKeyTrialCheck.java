package org.beni.home.remote;

public final class HardwareKeyTrialCheck {
    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }

    public static void main(String[] args) {
        HardwareKeyTrial trial = new HardwareKeyTrial();
        trial.select(true);
        trial.press(27, 212, 1, 100);
        trial.press(27, 212, 1, 200);
        check(trial.release(27, 212, 2, 250, false) == null, "other input device");
        String camera = trial.release(27, 212, 1, 450, false);
        check(camera.contains("拍照键短按") && camera.contains("350 ms"), "single short press");
        check(trial.release(27, 212, 1, 460, false) == null, "repeated release");

        trial.select(false);
        trial.press(231, 582, 1, 1000);
        check(trial.release(231, 582, 1, 1400, false).contains("未达到"), "short voice press");
        trial.press(231, 582, 1, 2000);
        check(trial.release(231, 582, 1, 2550, false).contains("语音键长按"), "long voice press");
        trial.press(231, 582, 1, 3000);
        check(trial.release(231, 582, 1, 3700, true) == null, "cancelled release");
        trial.press(231, 582, 1, 4000);
        trial.cancel();
        check(trial.release(231, 582, 1, 4700, false) == null, "focus loss");
        System.out.println("小方机实体键离线测试通过");
    }
}
