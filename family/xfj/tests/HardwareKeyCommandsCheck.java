package org.beni.home.remote;

public final class HardwareKeyCommandsCheck {
    private static void check(boolean condition, String message) {
        if (!condition) throw new AssertionError(message);
    }

    public static void main(String[] args) {
        int[] shutter = {0}, voice = {0}, stops = {0}, cancelled = {0};
        HardwareKeyCommands keys = new HardwareKeyCommands(new HardwareKeyCommands.Actions() {
            public void shutter() { shutter[0]++; }
            public boolean startVoice() { voice[0]++; return true; }
            public void stopVoice() { stops[0]++; }
            public void cancelVoice() { cancelled[0]++; }
        });
        keys.press(true, 1, 100);
        check(!keys.press(true, 1, 150), "duplicate camera down");
        check(!keys.release(true, 2, 210, false), "unrelated device release");
        keys.release(true, 1, 230, false);
        check(shutter[0] == 1, "short press");
        keys.press(true, 1, 1000);
        keys.release(true, 1, 1500, false);
        keys.press(true, 1, 1700);
        keys.release(true, 1, 1900, true);
        check(shutter[0] == 1, "long and cancelled camera presses");

        keys.press(false, 1, 2000);
        keys.voiceHeld(2520);
        keys.release(false, 1, 2530, false);
        keys.voiceHeld(2600);
        check(voice[0] == 0 && stops[0] == 0, "short voice press must stay silent");
        keys.press(false, 1, 3000);
        keys.voiceHeld(3550);
        keys.voiceHeld(3800);
        check(voice[0] == 1 && stops[0] == 0, "starts while held, only once");
        keys.release(false, 1, 3900, false);
        check(stops[0] == 1, "release stops a held voice");
        keys.press(false, 1, 4000);
        keys.voiceHeld(4700);
        keys.cancel();
        keys.release(false, 1, 4800, false);
        check(voice[0] == 2 && stops[0] == 1 && cancelled[0] == 1, "focus loss cancels a held voice exactly once");
        keys.press(false, 1, 5000);
        keys.voiceHeld(5700);
        keys.release(false, 1, 5800, true);
        check(voice[0] == 3 && stops[0] == 1 && cancelled[0] == 2, "cancelled key release discards the question");
        System.out.println("小方机实体快门和喊话手势测试通过");
    }
}
