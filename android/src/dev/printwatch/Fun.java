package dev.printwatch;

import android.app.Activity;
import android.content.Context;
import android.graphics.Canvas;
import android.graphics.Paint;
import android.graphics.Path;
import android.view.View;
import android.view.ViewGroup;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.List;
import java.util.Random;

/** Easter eggs. They only draw on this phone's screen; nothing here talks to the printer. */
final class Fun {
    private Fun() { }

    /** A tugboat that rides the progress bar. */
    static final class Boat extends View {
        private int pct;
        private final Paint p = new Paint(Paint.ANTI_ALIAS_FLAG);
        Boat(Context c) { super(c); }
        void at(int v) { v = Math.max(0, Math.min(100, v)); if (v != pct) { pct = v; invalidate(); } }
        private void poly(Canvas cv, int col, float... a) {
            Path t = new Path();
            t.moveTo(a[0], a[1]);
            for (int i = 2; i < a.length; i += 2) t.lineTo(a[i], a[i + 1]);
            t.close();
            p.setColor(col);
            cv.drawPath(t, p);
        }
        @Override protected void onDraw(Canvas cv) {
            float k = getHeight() / 32f, w = 46 * k, x = Math.max(0, Math.min(getWidth() - w, getWidth() * pct / 100f - w / 2));
            cv.save();
            cv.translate(x, 0);
            cv.scale(k, k);
            cv.rotate((float) Math.sin(System.currentTimeMillis() / 420.0) * 3, 23, 28);
            poly(cv, 0xffe4e7ea, 3, 21, 43, 21, 38, 31, 10, 31);
            poly(cv, 0xffffb224, 3, 21, 43, 21, 41.8f, 23.6f, 4.4f, 23.6f);
            poly(cv, 0xffc7cdd2, 14, 11, 29, 11, 29, 21, 14, 21);
            poly(cv, 0xff23272b, 17, 14, 21, 14, 21, 18, 17, 18);
            poly(cv, 0xff23272b, 23, 14, 27, 14, 27, 18, 23, 18);
            poly(cv, 0xffe4e7ea, 12, 8.5f, 31, 8.5f, 31, 11, 12, 11);
            poly(cv, 0xffff7d76, 24, 2, 28, 2, 28, 8.5f, 24, 8.5f);
            cv.restore();
            if (isShown()) postInvalidateDelayed(60);
        }
    }

    interface Painter { void draw(Canvas c, float t, int w, int h); }

    private static void overlay(Activity a, final long ms, final Painter d) {
        final ViewGroup root = (ViewGroup) a.getWindow().getDecorView();
        if (root.findViewWithTag("fun") != null) return;
        final long t0 = System.currentTimeMillis();
        final View v = new View(a) {
            @Override protected void onDraw(Canvas c) {
                long t = System.currentTimeMillis() - t0;
                if (t <= ms) { d.draw(c, t / 1000f, getWidth(), getHeight()); postInvalidateOnAnimation(); }
            }
        };
        v.setTag("fun");
        root.addView(v, new ViewGroup.LayoutParams(-1, -1));
        root.postDelayed(new Runnable() { public void run() { root.removeView(v); } }, ms);
    }

    /** A print finished: scraps of the filaments that are loaded. */
    static void confetti(Activity a, JSONObject printer) {
        final List<Integer> cs = new ArrayList<>();
        JSONObject ams = printer == null ? null : printer.optJSONObject("ams");
        JSONArray t = ams == null ? null : ams.optJSONArray("trays");
        for (int i = 0; t != null && i < t.length(); i++) {
            JSONObject x = t.optJSONObject(i);
            int c = x == null || x.optBoolean("empty") ? 0 : Ui.visible(x.optString("color"));
            if (c != 0) cs.add(c);
        }
        if (cs.isEmpty()) { cs.add(Ui.ACCENT); cs.add(Ui.TEXT); cs.add(Ui.OK); }
        final float dp = a.getResources().getDisplayMetrics().density;
        final Paint p = new Paint(Paint.ANTI_ALIAS_FLAG);
        overlay(a, 4200, new Painter() { public void draw(Canvas c, float s, int w, int h) {
            Random r = new Random(7);
            for (int i = 0; i < 130; i++) {
                float x = .5f + (r.nextFloat() - .5f) * .3f, vx = (r.nextFloat() - .5f) * 1.1f, vy = -.75f - r.nextFloat() * .7f;
                float rot = r.nextFloat() * 360, z = (5 + r.nextFloat() * 6) * dp;
                c.save();
                c.translate((x + vx * s) * w, h * (.95f + vy * s + .62f * s * s));
                c.rotate(rot + s * 280);
                p.setColor(cs.get(i % cs.size()));
                c.drawRect(-z / 2, -z / 5, z / 2, z / 5, p);
                c.restore();
            }
        } });
    }

    static void spaghetti(Activity a) {
        final float dp = a.getResources().getDisplayMetrics().density;
        final Paint p = new Paint(Paint.ANTI_ALIAS_FLAG);
        p.setStyle(Paint.Style.STROKE);
        p.setStrokeCap(Paint.Cap.ROUND);
        p.setStrokeJoin(Paint.Join.ROUND);
        overlay(a, 5000, new Painter() { public void draw(Canvas c, float s, int w, int h) {
            Random r = new Random(3);
            for (int i = 0; i < 44; i++) {
                float x = r.nextFloat() * w, y = -r.nextFloat() * 1.3f, v = .35f + r.nextFloat() * .35f;
                float len = (70 + r.nextFloat() * 110) * dp, ph = r.nextFloat() * 7;
                p.setColor(i % 3 == 0 ? Ui.ACCENT : 0xfff2d48a);
                p.setStrokeWidth((3 + r.nextFloat() * 3) * dp);
                Path t = new Path();
                for (int k = 0; k <= 42; k++) {
                    float px = x + (float) Math.sin(k * .233 + ph + s * 3) * 15 * dp, py = (y + v * s) * h + k * len / 42;
                    if (k == 0) t.moveTo(px, py); else t.lineTo(px, py);
                }
                c.drawPath(t, p);
            }
        } });
    }

    static String quip(JSONObject p) {
        if (p == null) return "Nobody home.";
        int c = p.optInt("percent", -1);
        if (c == 42) return "42%. Don't panic.";
        if (c == 0) return "The hardest part is layer one. No pressure.";
        if (c == 99) return "99%. Printers also slow down when they're being watched.";
        if (c == 100) return "Now wait for the plate to cool. You won't, but you should.";
        String[] q = {p.optInt("layer") + " layers down. Every one of them landed on the last one.", "Supports: the part you print to throw away.",
                "Nozzle says hi. It's about " + Math.round(p.optDouble("nozzle", 0)) + "\u00b0 and can't shake hands.",
                "Watching won't make it faster. It will make it better, though.",
                "Somewhere, a calibration cube is proud of you.", "Fun fact: this message used 0 g of filament."};
        return q[new Random().nextInt(q.length)];
    }
}
