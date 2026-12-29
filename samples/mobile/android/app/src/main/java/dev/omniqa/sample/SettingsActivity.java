package dev.omniqa.sample;

import android.app.Activity;
import android.os.Bundle;
import android.widget.LinearLayout;
import android.widget.Switch;
import android.widget.TextView;

public class SettingsActivity extends Activity {
    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        LinearLayout list = new LinearLayout(this);
        list.setOrientation(LinearLayout.VERTICAL);
        TextView title = new TextView(this);
        title.setText("App settings");
        list.addView(title);
        Switch dark = new Switch(this);
        dark.setId(R.id.dark_mode);
        dark.setText("Dark mode");
        list.addView(dark);
        setContentView(list);
    }
}
