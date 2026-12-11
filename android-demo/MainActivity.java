package io.kamten.focusdemo;

import android.app.Activity;
import android.content.Intent;
import android.os.Bundle;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

/** 提供只含固定标记、确认和复位动作的测试界面。 */
public final class MainActivity extends Activity {
    /** 当前演示状态，UI 测试通过无障碍描述读取。 */
    private String state = "ready";
    private TextView status;
    private Button select;
    private Button confirm;
    private Button reset;

    /** 构建演示控件并读取启动时的固定动作。 */
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        LinearLayout layout = new LinearLayout(this);
        layout.setOrientation(LinearLayout.VERTICAL);
        layout.setPadding(36, 72, 36, 36);
        TextView title = new TextView(this);
        title.setText("Kamten Focus Demo");
        title.setTextSize(26);
        layout.addView(title);
        status = new TextView(this);
        status.setTextSize(21);
        layout.addView(status);
        select = addButton(layout, "标记条目", "select");
        confirm = addButton(layout, "确认标记", "confirm");
        reset = addButton(layout, "复位", "reset");
        setContentView(layout);
        draw();
        handle(getIntent());
    }

    /** 将来自自建测试适配器的下一步映射到同一控件。 */
    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        handle(intent);
    }

    /** 新建具有稳定无障碍标识的按钮。 */
    private Button addButton(LinearLayout layout, String label, String action) {
        Button button = new Button(this);
        button.setText(label);
        button.setContentDescription("kamten-action:" + action);
        button.setOnClickListener(view -> {
            if ("reset".equals(action)) state = "ready";
            if ("select".equals(action) && "ready".equals(state)) state = "selected";
            if ("confirm".equals(action) && "selected".equals(state)) state = "done";
            draw();
        });
        layout.addView(button);
        return button;
    }

    /** 同步显示状态和可用控件。 */
    private void draw() {
        status.setText(state);
        status.setContentDescription("kamten-state:" + state);
        select.setEnabled("ready".equals(state));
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
