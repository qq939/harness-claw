package com.harness.ocs.tv;

import android.app.Activity;
import android.app.AlertDialog;
import android.app.Dialog;
import android.content.SharedPreferences;
import android.graphics.Color;
import android.graphics.drawable.ColorDrawable;
import android.os.Bundle;
import android.text.InputType;
import android.text.TextUtils;
import android.view.Gravity;
import android.view.View;
import android.view.ViewGroup;
import android.view.Window;
import android.widget.Button;
import android.widget.EditText;
import android.widget.LinearLayout;
import android.widget.ProgressBar;
import android.widget.ScrollView;
import android.widget.TextView;

/**
 * 只负责弹「切换服务器」对话框（电视上没法输网址，这是唯一入口）。
 *
 * <p>列表不是写死的：每次打开都从 OCS 公网 /api/net + /api/servers 取 LAN/公网地址，
 * 并行探测后 LAN 优先、公网兜底；不可达的格子只显示「不可达」，不显示会误导人的地址。
 * 选完写进 SharedPreferences 就关掉，调用方在 onResume 里发现地址变了会自己重载。</p>
 */
public class ServerDialogActivity extends Activity {
    private Dialog dialog;
    private volatile boolean destroyed;

    static final String PREFS = "ocs_tv";
    static final String KEY_URL = "base_url";
    static final String DEFAULT_URL = ServerRegistry.REGISTRY_BASE;

    private static final int BG = 0xFF12161F;         // 实色背景，绝不半透明
    private static final int CARD = 0xFF1C2431;
    private static final int CARD_EMPTY = 0xFF171C25;
    private static final int FOCUS = 0xFF2D4C78;
    private static final int TEXT = 0xFFF2F6FC;
    private static final int MUTED = 0xFFB9C4D4;
    private static final int CURRENT = 0xFF8CC8FF;
    private static final int LAN = 0xFF7EE2A8;
    private static final int PUBLIC = 0xFF7CB7FF;
    private static final int BAD = 0xFFFF8A80;

    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);
        setFinishOnTouchOutside(true);
        showLoading();
        loadAsync();
    }

    private String baseUrl() {
        SharedPreferences sp = getSharedPreferences(PREFS, MODE_PRIVATE);
        return sp.getString(KEY_URL, DEFAULT_URL);
    }

    private void save(String url) {
        getSharedPreferences(PREFS, MODE_PRIVATE).edit().putString(KEY_URL, url).apply();
        android.util.Log.i("OCS-TV", "switch server -> " + url);
        finish();
    }

    private void loadAsync() {
        new Thread(new Runnable() {
            @Override
            public void run() {
                final ServerRegistry.Snapshot snap = ServerRegistry.discover(true);
                runOnUiThread(new Runnable() {
                    @Override
                    public void run() {
                        if (!destroyed && !isFinishing()) render(snap);
                    }
                });
            }
        }, "server-dialog-registry").start();
    }

    private int dp(int v) {
        return Math.round(v * getResources().getDisplayMetrics().density);
    }

    private void ensureDialog(View content) {
        if (dialog == null) {
            dialog = new Dialog(this);
            dialog.requestWindowFeature(Window.FEATURE_NO_TITLE);
            dialog.setCanceledOnTouchOutside(true);
            dialog.setContentView(content);
            dialog.show();
            Window w = dialog.getWindow();
            if (w != null) {
                w.setBackgroundDrawable(new ColorDrawable(BG));
                w.setDimAmount(0.88f);
                w.setGravity(Gravity.CENTER);
                int h = Math.round(getResources().getDisplayMetrics().heightPixels * 0.88f);
                w.setLayout(ViewGroup.LayoutParams.MATCH_PARENT, h);
            }
        } else {
            dialog.setContentView(content);
        }
    }

    private LinearLayout page() {
        LinearLayout root = new LinearLayout(this);
        root.setOrientation(LinearLayout.VERTICAL);
        root.setBackgroundColor(BG);
        int p = dp(22);
        root.setPadding(p, p, p, p);
        return root;
    }

    private TextView title() {
        TextView t = new TextView(this);
        t.setText("服务器");
        t.setTextSize(24);
        t.setTextColor(TEXT);
        t.setGravity(Gravity.START);
        return t;
    }

    private void showLoading() {
        LinearLayout root = page();
        root.addView(title());

        TextView msg = new TextView(this);
        msg.setText("正在从 OCS 公网获取服务器地址，并探测内网/公网…");
        msg.setTextSize(16);
        msg.setTextColor(MUTED);
        msg.setPadding(0, dp(12), 0, dp(18));
        root.addView(msg);

        ProgressBar pb = new ProgressBar(this);
        LinearLayout.LayoutParams plp = new LinearLayout.LayoutParams(dp(42), dp(42));
        plp.gravity = Gravity.CENTER_HORIZONTAL;
        root.addView(pb, plp);

        Button cancel = new Button(this);
        cancel.setText("取消");
        cancel.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                finish();
            }
        });
        LinearLayout btns = new LinearLayout(this);
        btns.setGravity(Gravity.END);
        btns.setPadding(0, dp(18), 0, 0);
        btns.addView(cancel, new LinearLayout.LayoutParams(dp(160), ViewGroup.LayoutParams.WRAP_CONTENT));
        root.addView(btns);

        ensureDialog(root);
        cancel.requestFocus();
    }

    /** 遥控器友好：每台一行两格，左公网右内网；可获焦、按 OK 选中。 */
    private void render(ServerRegistry.Snapshot snap) {
        LinearLayout root = page();
        root.addView(title());

        TextView sub = new TextView(this);
        sub.setText("来源：ocs.dimond.top/api/net + /api/servers · 内网可达优先");
        sub.setTextSize(13);
        sub.setTextColor(MUTED);
        sub.setPadding(0, dp(4), 0, dp(8));
        root.addView(sub);

        TextView status = new TextView(this);
        status.setTextSize(13);
        status.setTextColor(MUTED);
        status.setPadding(0, 0, 0, dp(12));
        if (snap == null || snap.servers.isEmpty()) {
            status.setText("获取失败：连不上 OCS registry，请检查电视网络后重试");
            status.setTextColor(BAD);
        } else if (snap.stale) {
            status.setText("registry 本轮获取失败，显示上次缓存（探测 " + snap.servers.size()
                    + " 台，可用 " + snap.reachableCount() + " 台）");
            status.setTextColor(0xFFFFC46B);
        } else {
            status.setText("已探测 " + snap.servers.size() + " 台，可用 "
                    + snap.reachableCount() + " 台 · LAN 不通自动用公网");
        }
        root.addView(status);

        View firstFocus = null;
        View currentFocus = null;
        if (snap != null) {
            for (ServerRegistry.Endpoint e : snap.servers) {
                LinearLayout row = new LinearLayout(this);
                row.setOrientation(LinearLayout.HORIZONTAL);
                row.setPadding(0, dp(4), 0, dp(4));

                View pub = cell(e.name, "公网", e.pub, e.pubOk, false);
                View lan = cell(e.name, "内网", e.lan, e.lanOk, true);
                row.addView(pub, weight());
                row.addView(lan, weight());
                root.addView(row);

                if (firstFocus == null) {
                    if (e.pubOk && !e.pub.isEmpty()) firstFocus = pub;
                    else if (e.lanOk && !e.lan.isEmpty()) firstFocus = lan;
                }
                if (sameUrl(e.pub, baseUrl())) currentFocus = pub;
                if (sameUrl(e.lan, baseUrl())) currentFocus = lan;
            }
        }

        LinearLayout btns = new LinearLayout(this);
        btns.setOrientation(LinearLayout.HORIZONTAL);
        btns.setPadding(0, dp(16), 0, 0);

        Button manual = new Button(this);
        manual.setText("手动输入…");
        manual.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                showManual();
            }
        });
        btns.addView(manual, weight());

        if (snap == null || snap.servers.isEmpty()) {
            Button retry = new Button(this);
            retry.setText("重试");
            retry.setOnClickListener(new View.OnClickListener() {
                @Override
                public void onClick(View v) {
                    showLoading();
                    loadAsync();
                }
            });
            btns.addView(retry, weight());
        }

        Button cancel = new Button(this);
        cancel.setText("取消");
        cancel.setOnClickListener(new View.OnClickListener() {
            @Override
            public void onClick(View v) {
                finish();
            }
        });
        btns.addView(cancel, weight());
        root.addView(btns);

        ScrollView sv = new ScrollView(this);
        sv.setBackgroundColor(BG);
        sv.addView(root, new ScrollView.LayoutParams(
                ViewGroup.LayoutParams.MATCH_PARENT, ViewGroup.LayoutParams.WRAP_CONTENT));

        ensureDialog(sv);
        View focus = currentFocus != null ? currentFocus : firstFocus;
        if (focus != null) focus.requestFocus();
        else manual.requestFocus();
    }

    private LinearLayout.LayoutParams weight() {
        return new LinearLayout.LayoutParams(0,
                LinearLayout.LayoutParams.WRAP_CONTENT, 1f);
    }

    /** 一格里三行：实例·类型、地址/不可达、当前标记；实色卡片保证对比度。 */
    private View cell(String name, String kind, final String url,
                      boolean ok, boolean alignRight) {
        final boolean empty = url == null || url.isEmpty();
        final boolean current = ok && sameUrl(url, baseUrl());

        LinearLayout box = new LinearLayout(this);
        box.setOrientation(LinearLayout.VERTICAL);
        int p = dp(14);
        box.setPadding(p, p, p, p);
        box.setBackgroundColor(ok ? CARD : CARD_EMPTY);

        TextView tag = new TextView(this);
        String label = name.toUpperCase(java.util.Locale.US) + " · " + kind;
        if (current) label += " · 当前";
        tag.setText(label);
        tag.setTextSize(13);
        tag.setTextColor(empty ? MUTED : (!ok ? BAD : ("内网".equals(kind) ? LAN : PUBLIC)));
        if (alignRight) tag.setGravity(Gravity.END);

        TextView tv = new TextView(this);
        if (empty) {
            tv.setText("—");
        } else if (!ok) {
            tv.setText("不可达");
        } else {
            tv.setText(url);
        }
        tv.setTextSize(16);
        tv.setTextColor(empty ? MUTED : (!ok ? BAD : (current ? CURRENT : TEXT)));
        tv.setSingleLine(true);
        tv.setEllipsize(TextUtils.TruncateAt.MIDDLE);
        if (alignRight) tv.setGravity(Gravity.END);

        TextView hint = new TextView(this);
        if (current) hint.setText("已选择");
        else if (empty) hint.setText("registry 未提供");
        else if (!ok) hint.setText("探测失败");
        else hint.setText("按 OK 使用");
        hint.setTextSize(11);
        hint.setTextColor(!empty && !ok ? BAD : MUTED);
        if (alignRight) hint.setGravity(Gravity.END);

        box.addView(tag);
        box.addView(tv);
        box.addView(hint);

        if (!empty && ok) {
            box.setFocusable(true);
            box.setFocusableInTouchMode(true);
            box.setOnFocusChangeListener(new View.OnFocusChangeListener() {
                @Override
                public void onFocusChange(View v, boolean has) {
                    v.setBackgroundColor(has ? FOCUS : (current ? 0xFF22364F : CARD));
                }
            });
            box.setOnClickListener(new View.OnClickListener() {
                @Override
                public void onClick(View v) {
                    save(url);
                }
            });
        } else {
            box.setFocusable(false);
        }
        return box;
    }

    private boolean sameUrl(String a, String b) {
        return ServerRegistry.clean(a).equals(ServerRegistry.clean(b));
    }

    private void showManual() {
        EditText et = new EditText(this);
        et.setInputType(InputType.TYPE_TEXT_VARIATION_URI);
        et.setText(baseUrl());
        new AlertDialog.Builder(this)
                .setTitle("服务器地址")
                .setView(et)
                .setPositiveButton("保存", (d, w) -> {
                    String v = et.getText().toString().trim();
                    if (!v.isEmpty()) {
                        if (!v.startsWith("http://") && !v.startsWith("https://")) v = "http://" + v;
                        save(ServerRegistry.clean(v));
                    } else {
                        finish();
                    }
                })
                .setNegativeButton("取消", (d, w) -> finish())
                .show();
    }

    @Override
    protected void onDestroy() {
        destroyed = true;
        if (dialog != null && dialog.isShowing()) {
            try {
                dialog.dismiss();
            } catch (Exception ignored) {
            }
        }
        super.onDestroy();
    }
}
