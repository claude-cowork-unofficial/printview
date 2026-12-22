package dev.printwatch;

import android.content.Context;
import android.content.res.ColorStateList;
import android.graphics.Color;
import android.graphics.Typeface;
import android.graphics.drawable.ClipDrawable;
import android.graphics.drawable.Drawable;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.LayerDrawable;
import android.graphics.drawable.RippleDrawable;
import android.view.Gravity;
import android.view.View;
import android.widget.Button;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.TextView;

/** Shared look: graphite, flat cards, amber for actions, and the real filament color for progress and spools. */
final class Ui {
    static final int BG = Color.parseColor("#111315");
    static final int SURFACE = Color.parseColor("#1a1d20");
    static final int SURFACE2 = Color.parseColor("#262a2f");
    static final int LINE = Color.parseColor("#343a40");
    static final int TEXT = Color.parseColor("#eef0f1");
    static final int MUTED = Color.parseColor("#a9b0b7");
    static final int FAINT = Color.parseColor("#868e96");
    static final int ACCENT = Color.parseColor("#ffb224");
    static final int OK = Color.parseColor("#34d399");
    static final int DANGER = Color.parseColor("#ff5d55");
    static final int INFO = Color.parseColor("#60a5fa");
    static final Typeface MONO = Typeface.MONOSPACE;
    static final Typeface MEDIUM = Typeface.create("sans-serif-medium", Typeface.NORMAL);
    static final Typeface LIGHT = Typeface.create("sans-serif-light", Typeface.NORMAL);
    static final Typeface REGULAR = Typeface.create("sans-serif", Typeface.NORMAL);

    static int dp(Context c, float v) {
        return (int) (v * c.getResources().getDisplayMetrics().density + 0.5f);
    }

    static int alpha(int color, float a) {
        return (Math.round(a * 255) << 24) | (color & 0x00ffffff);
    }

    static GradientDrawable box(Context c, int fill, int stroke, float radiusDp) {
        GradientDrawable g = new GradientDrawable();
        g.setColor(fill);
        g.setCornerRadius(dp(c, radiusDp));
        if (stroke != 0) g.setStroke(dp(c, 1), stroke);
        return g;
    }

    /** Background with a touch ripple. */
    static Drawable press(Context c, int fill, int stroke, float radiusDp) {
        return new RippleDrawable(ColorStateList.valueOf(Color.parseColor("#26ffffff")),
                box(c, fill, stroke, radiusDp), box(c, Color.WHITE, 0, radiusDp));
    }

    static LinearLayout card(Context c) {
        LinearLayout l = new LinearLayout(c);
        l.setOrientation(LinearLayout.VERTICAL);
        l.setBackground(box(c, SURFACE, 0, 16));
        int p = dp(c, 16);
        l.setPadding(p, p, p, p);
        LinearLayout.LayoutParams lp = new LinearLayout.LayoutParams(-1, -2);
        lp.topMargin = dp(c, 12);
        l.setLayoutParams(lp);
        return l;
    }

    static TextView text(Context c, String s, float sp, int color, boolean bold) {
        TextView t = new TextView(c);
        t.setText(s);
        t.setTextSize(sp);
        t.setTextColor(color);
        t.setTypeface(bold ? MEDIUM : REGULAR);
        t.setIncludeFontPadding(false);
        t.setLineSpacing(0, 1.15f);
        return t;
    }

    /** Numbers that don't jump around as digits change. */
    static TextView num(Context c, String s, float sp, int color, Typeface tf) {
        TextView t = text(c, s, sp, color, false);
        t.setTypeface(tf);
        t.setFontFeatureSettings("tnum");
        return t;
    }

    static TextView heading(Context c, String s) {
        TextView t = text(c, s, 16.5f, TEXT, true);
        t.setPadding(0, 0, 0, dp(c, 2));
        return t;
    }

    static Button button(Context c, String s, int fill, int textColor, int stroke) {
        Button b = new Button(c);
        b.setText(s);
        b.setAllCaps(false);
        b.setTextSize(16);
        b.setTypeface(MEDIUM);
        b.setTextColor(textColor);
        b.setBackground(press(c, fill, 0, 12));
        b.setStateListAnimator(null);
        b.setMinHeight(dp(c, 50));
        b.setMinimumHeight(dp(c, 50));
        return b;
    }

    /** Round icon button. */
    static ImageView iconButton(Context c, String icon, int color, int fill) {
        ImageView v = new ImageView(c);
        v.setImageDrawable(Icons.of(c, icon, color, 22));
        v.setScaleType(ImageView.ScaleType.CENTER);
        v.setBackground(press(c, fill, 0, 99));
        v.setClickable(true);
        return v;
    }

    static void icon(Button b, String icon, int color) {
        Context c = b.getContext();
        b.setCompoundDrawablesRelative(icon == null ? null : Icons.of(c, icon, color, 20), null, null, null);
        b.setCompoundDrawablePadding(dp(c, 8));
        b.setGravity(Gravity.CENTER);
    }

    static ProgressBar bar(Context c, int color) {
        ProgressBar p = new ProgressBar(c, null, android.R.attr.progressBarStyleHorizontal);
        p.setMax(1000);
        GradientDrawable track = box(c, SURFACE2, 0, 99);
        GradientDrawable fillD = box(c, Color.WHITE, 0, 99);
        LayerDrawable ld = new LayerDrawable(new Drawable[]{track, new ClipDrawable(fillD, Gravity.START, ClipDrawable.HORIZONTAL)});
        ld.setId(0, android.R.id.background);
        ld.setId(1, android.R.id.progress);
        p.setProgressDrawable(ld);
        p.setProgressTintList(ColorStateList.valueOf(color));
        p.setLayoutParams(new LinearLayout.LayoutParams(-1, dp(c, 8)));
        return p;
    }

    /** The active filament's color, lightened if it is too dark to see; 0 if unknown. */
    static int filament(org.json.JSONObject printer) {
        org.json.JSONObject a = printer == null ? null : printer.optJSONObject("ams");
        if (a == null) return 0;
        org.json.JSONArray t = a.optJSONArray("trays");
        for (int i = 0; t != null && i < t.length(); i++)
            if (t.optJSONObject(i) != null && t.optJSONObject(i).optBoolean("active")) return visible(t.optJSONObject(i).optString("color"));
        org.json.JSONObject e = a.optJSONObject("external");
        return e != null && e.optBoolean("active") ? visible(e.optString("color")) : 0;
    }

    static int visible(String hex) {
        int c;
        try { c = Color.parseColor(hex) | 0xff000000; } catch (Exception e) { return 0; }
        double lum = (0.2126 * Color.red(c) + 0.7152 * Color.green(c) + 0.0722 * Color.blue(c)) / 255;
        if (lum >= 0.16) return c;
        return Color.rgb((int) (Color.red(c) * .45 + 170 * .55), (int) (Color.green(c) * .45 + 178 * .55), (int) (Color.blue(c) * .45 + 186 * .55));
    }

    /** A spool seen from the side; the colored ring is as thick as what's left on it. */
    static View reel(Context c, final String hex, final int left, final boolean empty, int sizeDp) {
        View v = new View(c) {
            @Override protected void onDraw(android.graphics.Canvas cv) {
                android.graphics.Paint p = new android.graphics.Paint(android.graphics.Paint.ANTI_ALIAS_FLAG);
                float x = getWidth() / 2f, r = Math.min(getWidth(), getHeight()) / 2f - 1;
                if (empty) {
                    p.setStyle(android.graphics.Paint.Style.STROKE); p.setStrokeWidth(r * .09f); p.setColor(LINE);
                    p.setPathEffect(new android.graphics.DashPathEffect(new float[]{r * .3f, r * .22f}, 0));
                    cv.drawCircle(x, x, r * .92f, p);
                    return;
                }
                int col;
                try { col = Color.parseColor(hex) | 0xff000000; } catch (Exception e) { col = 0xff59616a; }
                p.setColor(0xff7a828a); cv.drawCircle(x, x, r, p);
                p.setColor(0xff3a4047); cv.drawCircle(x, x, r * .9f, p);
                p.setColor(col); cv.drawCircle(x, x, r * (.34f + .52f * (left < 0 ? 100 : Math.max(4, Math.min(100, left))) / 100f), p);
                p.setColor(0xff7a828a); cv.drawCircle(x, x, r * .3f, p);
                p.setColor(SURFACE); cv.drawCircle(x, x, r * .22f, p);
            }
        };
        v.setLayoutParams(new LinearLayout.LayoutParams(dp(c, sizeDp), dp(c, sizeDp)));
        return v;
    }

    static View space(Context c, int dpH) {
        View v = new View(c);
        v.setLayoutParams(new LinearLayout.LayoutParams(1, dp(c, dpH)));
        return v;
    }

    static LinearLayout row(Context c) {
        LinearLayout l = new LinearLayout(c);
        l.setOrientation(LinearLayout.HORIZONTAL);
        l.setGravity(Gravity.CENTER_VERTICAL);
        return l;
    }

    static LinearLayout.LayoutParams weight(float w) {
        return new LinearLayout.LayoutParams(0, -2, w);
    }

    static String mins(double m) {
        if (m < 0) return "--";
        int h = (int) (m / 60), mm = (int) (m % 60);
        return h > 0 ? h + "h " + (mm < 10 ? "0" : "") + mm + "m" : mm + "m";
    }

    /** AMS units 1-4, or AMS HT (unit 129 and up). */
    static String amsName(int unit) {
        return unit >= 128 ? "AMS HT" + (unit > 129 ? " " + (unit - 128) : "") : "AMS " + unit;
    }
}
