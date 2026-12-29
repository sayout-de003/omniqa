package dev.omniqa.sample;

import android.app.Activity;
import android.content.Intent;
import android.os.Bundle;
import android.text.InputType;
import android.view.View;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

/** A small app with three deliberate defects, marked DEFECT. It is only for OmniQA's own tests. */
public class MainActivity extends Activity {
    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        LinearLayout list = new LinearLayout(this);
        list.setOrientation(LinearLayout.VERTICAL);

        TextView title = new TextView(this);
        title.setText("Greeter");
        list.addView(title);

        EditText name = field(list, R.id.name, "Your name", InputType.TYPE_CLASS_TEXT);
        name.setSaveEnabled(false); // DEFECT: what was typed is lost when the device is turned
        field(list, R.id.pin, "PIN", InputType.TYPE_CLASS_TEXT | InputType.TYPE_TEXT_VARIATION_PASSWORD);

        TextView greeting = new TextView(this);
        greeting.setId(R.id.greeting);
        button(list, R.id.greet, "Greet", v -> greeting.setText("Hello " + name.getText()));
        button(list, R.id.settings, "Settings", v -> startActivity(new Intent(this, SettingsActivity.class)));
        button(list, R.id.help, "Help", v -> { }); // DEFECT: does nothing
        button(list, R.id.crash, "Crash", v -> {
            throw new IllegalStateException("The deliberate crash of the sample app"); // DEFECT
        });
        list.addView(greeting);

        ScrollView scroll = new ScrollView(this);
        scroll.addView(list);
        setContentView(scroll);
    }

    private EditText field(LinearLayout list, int id, String hint, int type) {
        EditText field = new EditText(this);
        field.setId(id);
        field.setHint(hint);
        field.setInputType(type);
        field.setSingleLine(true);
        field.setInputType(type); // setSingleLine replaces the password transformation
        list.addView(field);
        return field;
    }

    private void button(LinearLayout list, int id, String text, View.OnClickListener listener) {
        Button button = new Button(this);
        button.setId(id);
        button.setAllCaps(false);
        button.setText(text);
        button.setOnClickListener(listener);
        list.addView(button);
    }
}
