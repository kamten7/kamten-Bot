package io.kamten.focusdemo;

import android.app.Activity;
import android.content.Intent;
import android.content.res.ColorStateList;
import android.graphics.Insets;
import android.graphics.Typeface;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.RippleDrawable;
import android.graphics.drawable.StateListDrawable;
import android.os.Build;
import android.os.Bundle;
import android.view.Gravity;
import android.view.View;
import android.view.WindowInsets;
import android.view.WindowInsetsController;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.ScrollView;
import android.widget.TextView;

/** 提供只含固定标记、确认和复位动作的测试界面。 */
public final class MainActivity extends Activity {
    private static final int BACKGROUND = 0xff0d0f12;
    private static final int SURFACE = 0xff171a20;
    private static final int BORDER = 0xff343943;
    private static final int TEXT = 0xfff4f1ea;
    private static final int MUTED = 0xffa8afba;
    private static final int AMBER = 0xffefa852;
    private static final int GREEN = 0xff9bd6aa;

    /** 当前演示状态，UI 测试通过无障碍描述读取。 */
    private String state = "ready";
    /** 可访问的当前状态、下一步提示和两步进度。 */
    private TextView status;
    private TextView guidance;
    private ProgressBar progress;
    /** 可手动点击或通过固定动作调用的按钮。 */
    private Button select;
    private Button confirm;
    private Button reset;

    /** 构建演示控件并读取启动时的固定动作。 */
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        if (savedInstanceState != null) {
            state = savedInstanceState.getString("demo_state", "ready");
        }
        ScrollView screen = new ScrollView(this);
        screen.setBackgroundColor(BACKGROUND);
        screen.setFillViewport(true);
        LinearLayout container = column();
        container.setGravity(Gravity.CENTER_HORIZONTAL);
        container.setPadding(dp(24), dp(22), dp(24), dp(24));
        screen.addView(container);
        LinearLayout layout = column();
        // 平板上限制最大阅读宽度，横屏时将状态和动作并排放置。
        int width = Math.min(720, getResources().getConfiguration().screenWidthDp - 48);
        container.addView(layout, new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT,
                LinearLayout.LayoutParams.WRAP_CONTENT));
        container.addOnLayoutChangeListener((view, left, top, right, bottom,
                oldLeft, oldTop, oldRight, oldBottom) -> {
            int available = view.getWidth() - view.getPaddingLeft() - view.getPaddingRight();
            int target = Math.min(dp(720), available);
            if (target > 0 && layout.getLayoutParams().width != target) {
                layout.getLayoutParams().width = target;
                layout.requestLayout();
            }
        });
        setContentView(screen);
        fitSystemBars(screen);

        TextView brand = label("KAMTEN", 13, AMBER, true);
        brand.setLetterSpacing(0.24f);
        append(layout, brand, 0);
        append(layout, label("聚焦演示", 34, TEXT, true), 8);

        LinearLayout card = column();
        card.setBackground(panel(SURFACE, BORDER, 18));
        card.setPadding(dp(20), dp(18), dp(20), dp(20));
        append(card, label("当前状态", 13, MUTED, false), 0);
        status = label("", 26, AMBER, true);
        status.setAccessibilityLiveRegion(View.ACCESSIBILITY_LIVE_REGION_POLITE);
        append(card, status, 6);
        guidance = label("", 15, MUTED, false);
        append(card, guidance, 8);
        progress = new ProgressBar(this, null, android.R.attr.progressBarStyleHorizontal);
        progress.setMax(2);
        progress.setProgressBackgroundTintList(ColorStateList.valueOf(BORDER));
        progress.setImportantForAccessibility(View.IMPORTANT_FOR_ACCESSIBILITY_NO);
        append(card, progress, 14);
        LinearLayout actions = column();
        boolean wide = width >= 600;
        select = addButton(actions, "标记条目", "select", true, wide ? 0 : 24);
        confirm = addButton(actions, "确认标记", "confirm", true, 10);
        reset = addButton(actions, "复位", "reset", false, 14);
        if (wide) {
            LinearLayout row = new LinearLayout(this);
            row.setGravity(Gravity.TOP);
            LinearLayout.LayoutParams first = new LinearLayout.LayoutParams(
                    0, LinearLayout.LayoutParams.WRAP_CONTENT, 1);
            first.rightMargin = dp(20);
            row.addView(card, first);
            row.addView(actions, new LinearLayout.LayoutParams(
                    0, LinearLayout.LayoutParams.WRAP_CONTENT, 1));
            append(layout, row, 20);
        } else {
            append(layout, card, 26);
            append(layout, actions, 0);
        }
        draw();
        if (savedInstanceState == null) handle(getIntent());
    }

    /** 屏幕旋转或系统重建界面时保存已观察到的演示状态。 */
    @Override
    protected void onSaveInstanceState(Bundle outState) {
        outState.putString("demo_state", state);
        super.onSaveInstanceState(outState);
    }

    /** 将滚动区域放在系统栏和屏幕缺口以内，并保持系统图标清晰。 */
    private void fitSystemBars(ScrollView screen) {
        if (Build.VERSION.SDK_INT < Build.VERSION_CODES.R) return;
        getWindow().setDecorFitsSystemWindows(false);
        WindowInsetsController controller = getWindow().getInsetsController();
        if (controller != null) {
            controller.setSystemBarsAppearance(0,
                    WindowInsetsController.APPEARANCE_LIGHT_STATUS_BARS
                            | WindowInsetsController.APPEARANCE_LIGHT_NAVIGATION_BARS);
        }
        screen.setOnApplyWindowInsetsListener((view, insets) -> {
            Insets safe = insets.getInsets(
                    WindowInsets.Type.systemBars() | WindowInsets.Type.displayCutout());
            view.setPadding(safe.left, safe.top, safe.right, safe.bottom);
            return WindowInsets.CONSUMED;
        });
        screen.requestApplyInsets();
    }

    /** 创建承载页面或卡片内容的垂直容器。 */
    private LinearLayout column() {
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        return layout;
    }

    /** 创建指定字体大小、颜色和字重的文字。 */
    private TextView label(String text, int size, int color, boolean bold) {
        TextView view = new TextView(this);
        view.setText(text);
        view.setTextSize(size);
        view.setTextColor(color);
        if (bold) view.setTypeface(Typeface.DEFAULT, Typeface.BOLD);
        return view;
    }

    /** 将控件以自然高度和指定上间距加入垂直容器。 */
    private void append(LinearLayout layout, View child, int top) {
        LinearLayout.LayoutParams params = new LinearLayout.LayoutParams(
                LinearLayout.LayoutParams.MATCH_PARENT, LinearLayout.LayoutParams.WRAP_CONTENT);
        params.topMargin = dp(top);
        layout.addView(child, params);
    }

    /** 创建带描边的圆角背景。 */
    private GradientDrawable panel(int fill, int stroke, int radius) {
        GradientDrawable shape = new GradientDrawable();
        shape.setColor(fill);
        shape.setCornerRadius(dp(radius));
        shape.setStroke(dp(1), stroke);
        return shape;
    }

    /** 将页面尺寸转换为当前设备密度下的像素。 */
    private int dp(int value) {
        return Math.round(value * getResources().getDisplayMetrics().density);
    }

    /** 将来自自建测试适配器的下一步映射到同一控件。 */
    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        handle(intent);
    }

    /** 新建具有稳定无障碍标识的按钮，并用配色区分可执行动作和复位。 */
    private Button addButton(LinearLayout layout, String label, String action,
                             boolean primary, int top) {
        Button button = new Button(this);
        button.setText(label);
        button.setTextSize(16);
        button.setTypeface(Typeface.DEFAULT, primary ? Typeface.BOLD : Typeface.NORMAL);
        button.setGravity(Gravity.CENTER);
        button.setMinHeight(dp(primary ? 56 : 48));
        button.setPadding(dp(16), dp(10), dp(16), dp(10));
        button.setStateListAnimator(null);
        button.setBackgroundTintList(null);
        int[] disabled = {-android.R.attr.state_enabled};
        int[] normal = {};
        button.setTextColor(new ColorStateList(new int[][]{disabled, normal},
                new int[]{MUTED, primary ? BACKGROUND : TEXT}));
        StateListDrawable background = new StateListDrawable();
        background.addState(disabled, panel(SURFACE, BORDER, 12));
        background.addState(normal, new RippleDrawable(
                ColorStateList.valueOf(primary ? 0x24000000 : 0x28ffffff),
                panel(primary ? AMBER : BACKGROUND, primary ? AMBER : BORDER, 12), null));
        button.setBackground(background);
        button.setContentDescription("kamten-action:" + action);
        button.setOnClickListener(view -> {
            if ("reset".equals(action)) state = "ready";
            if ("select".equals(action) && "ready".equals(state)) state = "selected";
            if ("confirm".equals(action) && "selected".equals(state)) state = "done";
            draw();
        });
        append(layout, button, top);
        return button;
    }

    /** 同步中文状态、下一步提示和按钮，并保留适配器读取的状态标识。 */
    private void draw() {
        boolean ready = "ready".equals(state);
        boolean done = "done".equals(state);
        status.setText(ready ? "等待标记" : done ? "已确认" : "等待确认");
        status.setTextColor(done ? GREEN : AMBER);
        status.setContentDescription("kamten-state:" + state);
        guidance.setText(ready ? "标记条目后即可确认。"
                : done ? "流程已完成，可以复位后重新演示。" : "条目已标记，可以确认。");
        progress.setProgress(ready ? 0 : done ? 2 : 1);
        progress.setProgressTintList(ColorStateList.valueOf(done ? GREEN : AMBER));
        select.setEnabled(ready);
        confirm.setEnabled("selected".equals(state));
    }

    /** 只接受本项目预定义的三种操作和三种回退状态。 */
    private void handle(Intent intent) {
        String action = intent.getStringExtra("demo_action");
        if (action == null) return;
        switch (action) {
            case "select": if (select.isEnabled()) select.performClick(); break;
            case "confirm": if (confirm.isEnabled()) confirm.performClick(); break;
            case "reset": reset.performClick(); break;
            case "restore_ready": state = "ready"; break;
            case "restore_selected": state = "selected"; break;
            case "restore_done": state = "done"; break;
            default: return;
        }
        draw();
    }
}
