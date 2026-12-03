package org.beni.home.remote;

import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.LinearGradient;
import android.graphics.Paint;
import android.graphics.RadialGradient;
import android.graphics.Shader;
import android.view.MotionEvent;
import android.view.View;

/** Relative touch origin, a circular dead zone and neutral output on release. */
public final class ThumbStick extends View {
    interface Listener { boolean allowed(); void changed(float vertical, float horizontal); void unavailable(); }

    private final Listener listener;
    private final Paint paint = new Paint(Paint.ANTI_ALIAS_FLAG);
    private int pointer = -1;
    private float startX, startY, x, y;
    private float radius;
    private Shader padShade;

    public ThumbStick(Context context, Listener listener) {
        super(context);
        this.listener = listener;
        setContentDescription(context.getString(R.string.drive_stick));
        setTag("drive-stick");
    }

    @Override protected void onSizeChanged(int width, int height, int oldWidth, int oldHeight) {
        radius = Math.min(width, height) * .44f;
        padShade = radius > 0 ? new RadialGradient(width / 2f, height / 2f, radius,
                new int[]{0xfff8f7f6, 0xffe8e5e3}, null, Shader.TileMode.CLAMP) : null;
    }

    public void reset() {
        pointer = -1;
        x = y = 0;
        listener.changed(0, 0);
        if (getParent() != null) getParent().requestDisallowInterceptTouchEvent(false);
        invalidate();
    }

    @Override public boolean onTouchEvent(MotionEvent event) {
        int action = event.getActionMasked();
        if (action == MotionEvent.ACTION_DOWN) {
            if (!listener.allowed()) {
                listener.unavailable();
                return true;
            }
            pointer = event.getPointerId(0);
            startX = event.getX();
            startY = event.getY();
            x = y = 0;
            listener.changed(0, 0);
            if (getParent() != null) getParent().requestDisallowInterceptTouchEvent(true);
            invalidate();
            return true;
        }
        if (action == MotionEvent.ACTION_CANCEL || action == MotionEvent.ACTION_UP ||
                (action == MotionEvent.ACTION_POINTER_UP && event.getPointerId(event.getActionIndex()) == pointer)) {
            reset();
            return true;
        }
        int index = event.findPointerIndex(pointer);
        if (action == MotionEvent.ACTION_MOVE && index >= 0 && radius > 0) {
            if (!listener.allowed()) {
                reset();
                return true;
            }
            float dx = (event.getX(index) - startX) / radius;
            float dy = (event.getY(index) - startY) / radius;
            float length = (float) Math.hypot(dx, dy);
            float output = length <= .15f ? 0 : Math.min(1, (length - .15f) / .85f) / length;
            x = dx * output;
            y = dy * output;
            listener.changed(-y, x);
            invalidate();
        }
        return true;
    }

    @Override protected void onDetachedFromWindow() {
        reset();
        super.onDetachedFromWindow();
    }

    @Override protected void onDraw(Canvas canvas) {
        super.onDraw(canvas);
        if (radius <= 0) return;

        float cx = getWidth() / 2f, cy = getHeight() / 2f;
        paint.setStyle(Paint.Style.FILL);
        paint.setShader(padShade);
        canvas.drawCircle(cx, cy, radius, paint);
        paint.setShader(null);

        paint.setStyle(Paint.Style.STROKE);
        paint.setStrokeWidth(Math.max(1, radius * .012f));
        paint.setColor(LightPalette.CONTROL_EDGE);
        canvas.drawCircle(cx, cy, radius, paint);
        paint.setColor(0xffaaa19d);
        float guide = radius * .72f;
        canvas.drawLine(cx - guide, cy, cx + guide, cy, paint);
        canvas.drawLine(cx, cy - guide, cx, cy + guide, paint);

        float knobRadius = radius * .29f;
        float knobX = cx + x * radius * .56f, knobY = cy + y * radius * .56f;
        boolean available = listener.allowed();
        paint.setStyle(Paint.Style.FILL);
        paint.setColor(Color.argb(28, 40, 40, 40));
        canvas.drawCircle(knobX, knobY + radius * .035f, knobRadius * 1.07f, paint);
        paint.setShader(new LinearGradient(knobX, knobY - knobRadius, knobX, knobY + knobRadius,
                available ? 0xffeea294 : 0xfff7f6f5, available ? LightPalette.BRAND : 0xffc9c3c0, Shader.TileMode.CLAMP));
        canvas.drawCircle(knobX, knobY, knobRadius, paint);
        paint.setShader(null);
        paint.setStyle(Paint.Style.STROKE);
        paint.setColor(available ? LightPalette.BRAND_LINE : LightPalette.CONTROL_EDGE);
        canvas.drawCircle(knobX, knobY, knobRadius, paint);
        paint.setStyle(Paint.Style.FILL);
    }
}
