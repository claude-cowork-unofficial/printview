package dev.printwatch;

import android.content.Context;
import android.content.SharedPreferences;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.ColorMatrix;
import android.graphics.ColorMatrixColorFilter;
import android.graphics.Paint;
import android.graphics.RectF;
import android.os.Bundle;
import android.view.MotionEvent;
import android.view.View;
import android.widget.Button;
import android.widget.CheckBox;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.SeekBar;
import android.widget.TextView;

/** Video settings: how the camera looks on this phone only (cut off edges, colors, greyscale, invert, flip). */
public class VideoFxActivity extends Base {
    static final String[] SL = {"bright", "contrast", "sat", "hue"};
    static final String[] SL_NAME = {"Brightness", "Contrast", "Saturation", "Hue shift"};
    static final int[][] SL_RANGE = {{20, 250, 100}, {20, 250, 100}, {0, 300, 100}, {0, 360, 0}};
    static final String[] CK = {"gray", "invert", "sepia", "night", "flipH", "flipV"};
    static final String[] CK_NAME = {"Greyscale", "Invert colors", "Sepia", "Night vision", "Flip sideways", "Flip upside down"};

    private final SeekBar[] bars = new SeekBar[SL.length];
    private final TextView[] vals = new TextView[SL.length];
    private CropView crop;
    private boolean front;
    private final android.os.Handler ui = new android.os.Handler(android.os.Looper.getMainLooper());
    private final CheckBox[] boxes = new CheckBox[CK.length];

    static SharedPreferences p(Context c) { return c.getSharedPreferences("videofx", Context.MODE_PRIVATE); }

    /** Apply the saved look to a camera view. Call after layout or whenever it may have changed. */
    static void apply(Context c, ImageView v) {
        if (v == null) return;
        SharedPreferences s = p(c);
        ColorMatrix m = new ColorMatrix();
        float b = s.getInt("bright", 100) / 100f, ct = s.getInt("contrast", 100) / 100f;
        ColorMatrix t = new ColorMatrix(new float[]{
                ct * b, 0, 0, 0, 128 * (1 - ct),
                0, ct * b, 0, 0, 128 * (1 - ct),
                0, 0, ct * b, 0, 128 * (1 - ct),
                0, 0, 0, 1, 0});
        m.postConcat(t);
        ColorMatrix sat = new ColorMatrix();
        sat.setSaturation(s.getInt("sat", 100) / 100f);
        m.postConcat(sat);
        int hue = s.getInt("hue", 0);
        if (hue != 0) m.postConcat(hueMatrix(hue));
        if (s.getBoolean("gray", false) || s.getBoolean("night", false)) {
            ColorMatrix g = new ColorMatrix(); g.setSaturation(0); m.postConcat(g);
        }
        if (s.getBoolean("sepia", false)) m.postConcat(new ColorMatrix(new float[]{
                .393f, .769f, .189f, 0, 0, .349f, .686f, .168f, 0, 0, .272f, .534f, .131f, 0, 0, 0, 0, 0, 1, 0}));
        if (s.getBoolean("night", false)) m.postConcat(new ColorMatrix(new float[]{
                .25f, 0, 0, 0, 0, 0, 1.3f, 0, 0, 10, 0, 0, .25f, 0, 0, 0, 0, 0, 1, 0}));
        if (s.getBoolean("invert", false)) m.postConcat(new ColorMatrix(new float[]{
                -1, 0, 0, 0, 255, 0, -1, 0, 0, 255, 0, 0, -1, 0, 255, 0, 0, 0, 1, 0}));
        v.setColorFilter(new ColorMatrixColorFilter(m));
        if (v.getTag() == null) {
            v.setTag("fit");
            v.addOnLayoutChangeListener(new View.OnLayoutChangeListener() {
                public void onLayoutChange(View x, int l, int t, int r, int bt, int a1, int a2, int a3, int a4) { fit((ImageView) x); }
            });
        }
        fit(v);
        if (v.getParent() instanceof android.view.ViewGroup) {
            android.view.ViewGroup g = (android.view.ViewGroup) v.getParent();
            g.setClipChildren(true);
            g.setClipToPadding(true);
        }
    }

    /** Show only the part inside the box (zoom, and cx/cy = its middle, 0..1000 of the picture). The rest is clipped
     *  away, so it doesn't come back in the black bars of a full-screen view. Call it again when the picture's shape changes. */
    static void fit(ImageView v) {
        SharedPreferences s = p(v.getContext());
        float z = Math.max(1, s.getInt("zoom", 100) / 100f), sx = s.getBoolean("flipH", false) ? -1 : 1, sy = s.getBoolean("flipV", false) ? -1 : 1;
        float half = .5f / z, cx = Math.max(half, Math.min(1 - half, s.getInt("cx", 500) / 1000f)), cy = Math.max(half, Math.min(1 - half, s.getInt("cy", 500) / 1000f));
        float W = v.getWidth(), H = v.getHeight(), a = 16 / 9f;
        android.graphics.drawable.Drawable d = v.getDrawable();
        if (d != null && d.getIntrinsicWidth() > 0 && d.getIntrinsicHeight() > 0) a = d.getIntrinsicWidth() / (float) d.getIntrinsicHeight();
        float w = v.getScaleType() == ImageView.ScaleType.CENTER_CROP ? Math.max(W, H * a) : Math.min(W, H * a), h = w / a;
        v.setScaleX(sx * z);
        v.setScaleY(sy * z);
        v.setTranslationX(sx * (.5f - cx) * w * z);
        v.setTranslationY(sy * (.5f - cy) * h * z);
        float l = (W - w) / 2 + (cx - half) * w, t = (H - h) / 2 + (cy - half) * h;
        android.graphics.Rect c = z > 1 && W > 0 ? new android.graphics.Rect(Math.round(l), Math.round(t), Math.round(l + w / z), Math.round(t + h / z)) : null;
        if (c == null ? v.getClipBounds() != null : !c.equals(v.getClipBounds())) v.setClipBounds(c);
    }

    private static ColorMatrix hueMatrix(float deg) {
        double a = Math.toRadians(deg);
        float c = (float) Math.cos(a), s = (float) Math.sin(a);
        float lr = .213f, lg = .715f, lb = .072f;
        return new ColorMatrix(new float[]{
                lr + c * (1 - lr) + s * (-lr), lg + c * (-lg) + s * (-lg), lb + c * (-lb) + s * (1 - lb), 0, 0,
                lr + c * (-lr) + s * .143f, lg + c * (1 - lg) + s * .140f, lb + c * (-lb) + s * -.283f, 0, 0,
                lr + c * (-lr) + s * (-(1 - lr)), lg + c * (-lg) + s * lg, lb + c * (1 - lb) + s * lb, 0, 0,
                0, 0, 0, 1, 0});
    }

    @Override
    protected void onCreate(Bundle b) {
        super.onCreate(b);
        final Context c = this;
        LinearLayout r = page("Back", "Video settings");
        TextView intro = Ui.text(c, "Changes how the camera looks on this phone only.", 13, Ui.MUTED, false);
        intro.setPadding(0, Ui.dp(c, 10), 0, 0);
        r.addView(intro);

        LinearLayout cut = Ui.card(c);
        cut.addView(Ui.text(c, "Cut off the edges", 16, Ui.TEXT, true));
        TextView how = Ui.text(c, "Drag the box over the part you want to see. Pull a corner to change its size.", 13, Ui.MUTED, false);
        how.setPadding(0, Ui.dp(c, 4), 0, Ui.dp(c, 10));
        cut.addView(how);
        crop = new CropView(c);
        cut.addView(crop, new LinearLayout.LayoutParams(-1, -2));
        Button whole = Ui.button(c, "Show the whole picture", Ui.SURFACE2, Ui.TEXT, 0);
        whole.setOnClickListener(new View.OnClickListener() {
            public void onClick(View v) { p(c).edit().remove("zoom").remove("cx").remove("cy").apply(); crop.load(); }
        });
        LinearLayout.LayoutParams wl = new LinearLayout.LayoutParams(-1, -2);
        wl.topMargin = Ui.dp(c, 10);
        cut.addView(whole, wl);
        LinearLayout.LayoutParams tl = new LinearLayout.LayoutParams(-1, -2);
        tl.topMargin = Ui.dp(c, 12);
        r.addView(cut, tl);

        LinearLayout card = Ui.card(c);
        for (int i = 0; i < SL.length; i++) {
            final int k = i;
            LinearLayout row = Ui.row(c);
            row.addView(Ui.text(c, SL_NAME[i], 14, Ui.TEXT, false), Ui.weight(1));
            vals[i] = Ui.text(c, "", 13, Ui.MUTED, false);
            row.addView(vals[i]);
            LinearLayout.LayoutParams rl = new LinearLayout.LayoutParams(-1, -2);
            rl.topMargin = Ui.dp(c, i == 0 ? 0 : 12);
            card.addView(row, rl);
            bars[i] = new SeekBar(c);
            bars[i].setMax(SL_RANGE[i][1] - SL_RANGE[i][0]);
            bars[i].setOnSeekBarChangeListener(new SeekBar.OnSeekBarChangeListener() {
                public void onProgressChanged(SeekBar s, int v, boolean user) {
                    if (!user) return;
                    p(c).edit().putInt(SL[k], v + SL_RANGE[k][0]).apply();
                    label(k);
                }
                public void onStartTrackingTouch(SeekBar s) { }
                public void onStopTrackingTouch(SeekBar s) { }
            });
            card.addView(bars[i], new LinearLayout.LayoutParams(-1, -2));
        }
        for (int i = 0; i < CK.length; i++) {
            final int k = i;
            boxes[i] = new CheckBox(c);
            boxes[i].setText(CK_NAME[i]);
            boxes[i].setTextColor(Ui.TEXT);
            boxes[i].setOnCheckedChangeListener(new android.widget.CompoundButton.OnCheckedChangeListener() {
                public void onCheckedChanged(android.widget.CompoundButton b, boolean on) {
                    p(c).edit().putBoolean(CK[k], on).apply();
                    crop.load();
                }
            });
            card.addView(boxes[i]);
        }
        LinearLayout.LayoutParams cl = new LinearLayout.LayoutParams(-1, -2);
        cl.topMargin = Ui.dp(c, 12);
        r.addView(card, cl);

        Button reset = Ui.button(c, "Reset", Ui.SURFACE2, Ui.TEXT, 0);
        reset.setOnClickListener(new View.OnClickListener() {
            public void onClick(View v) { p(c).edit().clear().apply(); load(); }
        });
        LinearLayout.LayoutParams bl = new LinearLayout.LayoutParams(-1, -2);
        bl.topMargin = Ui.dp(c, 12);
        r.addView(reset, bl);
        load();
    }

    private void label(int k) {
        int v = p(this).getInt(SL[k], SL_RANGE[k][2]);
        vals[k].setText(v + (SL[k].equals("hue") ? "°" : "%"));
    }

    private void load() {
        SharedPreferences s = p(this);
        for (int i = 0; i < SL.length; i++) {
            bars[i].setProgress(s.getInt(SL[i], SL_RANGE[i][2]) - SL_RANGE[i][0]);
            label(i);
        }
        for (int i = 0; i < CK.length; i++) boxes[i].setChecked(s.getBoolean(CK[i], false));
        crop.load();
    }

    @Override
    protected void onResume() { super.onResume(); front = true; poll(); }

    @Override
    protected void onPause() { front = false; super.onPause(); }

    private void poll() {
        if (!front) return;
        new Thread(new Runnable() { public void run() {
            Bitmap b = null;
            try {
                Api.Resp r = Api.get(VideoFxActivity.this, MainActivity.usbCam(VideoFxActivity.this) ? "/cam2.jpg" : "/snapshot.jpg", null, 8000);
                if (r.code == 200 && r.body != null) b = BitmapFactory.decodeByteArray(r.body, 0, r.body.length);
            } catch (Exception ignored) { }
            final Bitmap f = b;
            ui.post(new Runnable() { public void run() {
                if (!front) return;
                if (f != null) crop.picture(f);
                ui.postDelayed(new Runnable() { public void run() { poll(); } }, f != null ? 1500 : 3000);
            } });
        } }).start();
    }

    /** The whole picture with a box on it. The box always has the picture's shape, so the cut picture fills the screen. */
    static final class CropView extends View {
        private Bitmap pic;
        private float cx = .5f, cy = .5f, s = 1;                // the box as it looks on the screen, 0..1
        private float hx, hy, hcx, hcy, hs;
        private int kx, ky;
        private boolean fh, fv;
        private final Paint q = new Paint(Paint.ANTI_ALIAS_FLAG | Paint.FILTER_BITMAP_FLAG);

        CropView(Context c) { super(c); setContentDescription("Box over the camera picture: drag to choose what you see"); }

        void picture(Bitmap b) {
            boolean shape = pic == null || pic.getWidth() * b.getHeight() != b.getWidth() * pic.getHeight();
            pic = b;
            if (shape) requestLayout();
            invalidate();
        }

        void load() {
            SharedPreferences p = p(getContext());
            fh = p.getBoolean("flipH", false); fv = p.getBoolean("flipV", false);
            s = Math.min(1, 100f / p.getInt("zoom", 100));
            cx = p.getInt("cx", 500) / 1000f; cy = p.getInt("cy", 500) / 1000f;
            if (fh) cx = 1 - cx;
            if (fv) cy = 1 - cy;
            keep();
        }

        private void keep() {
            cx = Math.max(s / 2, Math.min(1 - s / 2, cx)); cy = Math.max(s / 2, Math.min(1 - s / 2, cy));
            invalidate();
        }

        @Override protected void onMeasure(int w, int h) {
            int W = MeasureSpec.getSize(w);
            setMeasuredDimension(W, pic == null ? W * 9 / 16 : W * pic.getHeight() / pic.getWidth());
        }

        @Override protected void onDraw(Canvas c) {
            float W = getWidth(), H = getHeight(), d = Ui.dp(getContext(), 1);
            c.drawColor(Color.BLACK);
            if (pic != null) {
                c.save(); c.scale(fh ? -1 : 1, fv ? -1 : 1, W / 2, H / 2);
                c.drawBitmap(pic, null, new RectF(0, 0, W, H), q); c.restore();
            }
            float l = (cx - s / 2) * W, t = (cy - s / 2) * H, r = l + s * W, b = t + s * H;
            q.setStyle(Paint.Style.FILL); q.setColor(0xa8000000);
            c.drawRect(0, 0, W, t, q); c.drawRect(0, b, W, H, q); c.drawRect(0, t, l, b, q); c.drawRect(r, t, W, b, q);
            q.setStyle(Paint.Style.STROKE); q.setColor(Ui.ACCENT); q.setStrokeWidth(2 * d);
            c.drawRect(l + d, t + d, r - d, b - d, q);
            q.setStrokeWidth(6 * d);
            float n = 18 * d, e = 3 * d;
            for (int i = 0; i < 4; i++) {
                float x = i % 2 == 0 ? l + e : r - e, y = i < 2 ? t + e : b - e, u = i % 2 == 0 ? n : -n, v = i < 2 ? n : -n;
                c.drawLine(x - Math.signum(u) * e, y, x + u, y, q); c.drawLine(x, y, x, y + v, q);
            }
            q.setStyle(Paint.Style.FILL); q.setColor(Color.WHITE);
        }

        @Override public boolean onTouchEvent(MotionEvent m) {
            float X = m.getX() / getWidth(), Y = m.getY() / getHeight();
            switch (m.getActionMasked()) {
                case MotionEvent.ACTION_DOWN:
                    getParent().requestDisallowInterceptTouchEvent(true);
                    float nx = Ui.dp(getContext(), 34) / (float) getWidth(), ny = Ui.dp(getContext(), 34) / (float) getHeight();
                    hx = X; hy = Y; hcx = cx; hcy = cy; hs = s;
                    float dl = Math.abs(X - cx + s / 2), dr = Math.abs(X - cx - s / 2), dt = Math.abs(Y - cy + s / 2), db = Math.abs(Y - cy - s / 2);
                    kx = Math.min(dl, dr) > nx ? 0 : dl < dr ? -1 : 1;
                    ky = Math.min(dt, db) > ny ? 0 : dt < db ? -1 : 1;
                    if (kx == 0 || ky == 0) kx = ky = 0;
                    return true;
                case MotionEvent.ACTION_MOVE:
                    if (kx != 0) {                              // the opposite corner stays where it is
                        float ax = hcx - kx * hs / 2, ay = hcy - ky * hs / 2;
                        s = Math.max((X - ax) * kx, (Y - ay) * ky);
                        s = Math.max(.25f, Math.min(s, Math.min(kx > 0 ? 1 - ax : ax, ky > 0 ? 1 - ay : ay)));
                        cx = ax + kx * s / 2; cy = ay + ky * s / 2;
                    } else { cx = hcx + X - hx; cy = hcy + Y - hy; }
                    keep();
                    return true;
                case MotionEvent.ACTION_UP:
                case MotionEvent.ACTION_CANCEL:
                    p(getContext()).edit().putInt("zoom", Math.max(100, Math.min(400, Math.round(100 / s))))
                            .putInt("cx", Math.round((fh ? 1 - cx : cx) * 1000)).putInt("cy", Math.round((fv ? 1 - cy : cy) * 1000)).apply();
                    return true;
            }
            return false;
        }
    }
}
