package com.harness.ocs.tv;

import android.util.Log;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.ByteArrayOutputStream;
import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.concurrent.Callable;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;

/**
 * 服务器地址只从 OCS 公网 registry 读取，不在 TV 里写死任何 0 段/8 段地址。
 *
 * <pre>
 *   GET https://ocs.dimond.top/api/net      -> OCS 自己的 lan_base / public_base
 *   GET https://ocs.dimond.top/api/servers  -> ODS/OAS/OBS/201... 的 lan_base / public_base
 * </pre>
 *
 * 拿到地址后对每台的 LAN、公网分别做一次 HTTP health 探测（并行、短超时）：
 * LAN 通就用 LAN，LAN 不通再用公网；两个都不通标记「不可达」，UI 不展示它的地址。
 * 只读上面两个 registry 接口，不做网段扫描、不遍历端口。
 */
final class ServerRegistry {

    private static final String TAG = "OCS-TV";
    static final String REGISTRY_BASE = "https://ocs.dimond.top";

    private static final int CONNECT_LAN_MS = 1200;
    private static final int READ_LAN_MS = 1500;
    private static final int CONNECT_PUBLIC_MS = 2000;
    private static final int READ_PUBLIC_MS = 2500;

    private static volatile Snapshot lastGood;

    private ServerRegistry() {
    }

    /** 一台实例：动态拿到的两个地址 + 探测结果。 */
    static final class Endpoint {
        final String name;
        final String lan;
        final String pub;
        volatile boolean lanOk;
        volatile boolean pubOk;
        volatile int lanMs;
        volatile int pubMs;

        Endpoint(String name, String lan, String pub) {
            this.name = name;
            this.lan = clean(lan);
            this.pub = clean(pub);
        }

        boolean reachable() {
            return lanOk || pubOk;
        }

        String selectedUrl() {
            if (lanOk && !lan.isEmpty()) return lan;
            if (pubOk && !pub.isEmpty()) return pub;
            return "";
        }

        String selectedKind() {
            if (lanOk && !lan.isEmpty()) return "内网";
            if (pubOk && !pub.isEmpty()) return "公网";
            return "不可达";
        }
    }

    /** 一次完整发现的结果；stale=true 表示 registry 本轮失败，列表是上次的缓存。 */
    static final class Snapshot {
        final List<Endpoint> servers;
        final boolean stale;
        final long at;

        Snapshot(List<Endpoint> servers, boolean stale, long at) {
            this.servers = servers;
            this.stale = stale;
            this.at = at;
        }

        Endpoint find(String url) {
            String u = clean(url);
            for (Endpoint e : servers) {
                if (u.equals(e.lan) || u.equals(e.pub)) return e;
            }
            return null;
        }

        String describe(String url) {
            Endpoint e = find(url);
            if (e == null) return "默认公网 " + url;
            return e.name + " " + e.selectedKind() + " " + url;
        }

        /**
         * 启动自动选服：已保存的地址所属实例仍可达就保留该实例（同实例内仍 LAN 优先），
         * 否则按 ODS -> OCS -> 任意可达 的顺序挑；全挂时回退公网 OCS。
         */
        String pick(String saved) {
            String s = clean(saved);
            if (!s.isEmpty()) {
                Endpoint e = find(s);
                // OCS 是 registry/API 入口，不作为默认播放页；旧版启动本来也总是先选 ODS。
                // 其它实例（OAS/OBS/ODS/201…）如果用户选过且仍可达，就保留。
                if (e != null && e.reachable() && !"ocs".equalsIgnoreCase(e.name)) {
                    return e.selectedUrl();
                }
            }
            String[] prefer = {"ods", "ocs"};
            for (String name : prefer) {
                for (Endpoint e : servers) {
                    if (name.equalsIgnoreCase(e.name) && e.reachable()) {
                        return e.selectedUrl();
                    }
                }
            }
            for (Endpoint e : servers) {
                if (e.reachable()) return e.selectedUrl();
            }
            return REGISTRY_BASE;
        }

        int reachableCount() {
            int n = 0;
            for (Endpoint e : servers) {
                if (e.reachable()) n++;
            }
            return n;
        }
    }

    /** 允许强制刷新；打开服务器弹窗时 force=true，启动时也 force=true。 */
    static synchronized Snapshot discover(boolean force) {
        Snapshot cached = lastGood;
        if (!force && cached != null && System.currentTimeMillis() - cached.at < 60000L) {
            return cached;
        }
        Exception last = null;
        // 电视刚开机/刚装完 APK 时 Wi-Fi 可能还没就绪，失败后短等再试一次。
        for (int attempt = 0; attempt < 2; attempt++) {
            try {
                Snapshot fresh = fetchAndProbe();
                lastGood = fresh;
                return fresh;
            } catch (Exception e) {
                last = e;
                if (attempt == 0) {
                    try {
                        Thread.sleep(700);
                    } catch (InterruptedException ignored) {
                        Thread.currentThread().interrupt();
                        break;
                    }
                }
            }
        }
        Log.w(TAG, "registry discover failed: " + last);
        if (cached != null) {
            return new Snapshot(cached.servers, true, cached.at);
        }
        return null;
    }

    private static Snapshot fetchAndProbe() throws Exception {
        Map<String, Endpoint> map = new LinkedHashMap<>();
        String ocsLan = "";
        String ocsPub = REGISTRY_BASE;
        boolean anyApi = false;

        // 两个接口互不依赖：其中一个失败仍保留另一个的结果。
        try {
            String body = httpGet(REGISTRY_BASE + "/api/net",
                    CONNECT_PUBLIC_MS, READ_PUBLIC_MS);
            JSONObject net = new JSONObject(body);
            ocsLan = clean(net.optString("lan_base", ""));
            String p = clean(net.optString("public_base", ""));
            if (!p.isEmpty()) ocsPub = p;
            anyApi = true;
            Log.i(TAG, "registry /api/net ocs lan=" + ocsLan + " public=" + ocsPub);
        } catch (Exception e) {
            Log.w(TAG, "registry /api/net failed: " + e);
        }

        try {
            String body = httpGet(REGISTRY_BASE + "/api/servers",
                    CONNECT_PUBLIC_MS, READ_PUBLIC_MS);
            JSONObject root = new JSONObject(body);
            JSONArray arr = root.optJSONArray("servers");
            if (arr != null) {
                for (int i = 0; i < arr.length(); i++) {
                    JSONObject o = arr.optJSONObject(i);
                    if (o == null) continue;
                    String name = o.optString("name", "").trim();
                    if (name.isEmpty()) continue;
                    String lan = clean(o.optString("lan_base", ""));
                    String pub = clean(o.optString("public_base", ""));
                    if ("ocs".equalsIgnoreCase(name)) {
                        if (ocsLan.isEmpty()) ocsLan = lan;
                        if (ocsPub.isEmpty() || REGISTRY_BASE.equals(ocsPub)) {
                            if (!pub.isEmpty()) ocsPub = pub;
                        }
                    } else {
                        map.put(name, new Endpoint(name, lan, pub));
                    }
                }
            }
            anyApi = true;
            Log.i(TAG, "registry /api/servers n=" + (arr == null ? 0 : arr.length()));
        } catch (Exception e) {
            Log.w(TAG, "registry /api/servers failed: " + e);
        }

        if (!anyApi) throw new Exception("both registry APIs failed");

        map.put("ocs", new Endpoint("ocs", ocsLan, ocsPub));
        List<Endpoint> list = new ArrayList<>(map.values());
        Collections.sort(list, new Comparator<Endpoint>() {
            @Override
            public int compare(Endpoint a, Endpoint b) {
                int ra = rank(a.name);
                int rb = rank(b.name);
                if (ra != rb) return ra - rb;
                return a.name.compareToIgnoreCase(b.name);
            }
        });

        probeAll(list);
        return new Snapshot(list, false, System.currentTimeMillis());
    }

    private static int rank(String name) {
        String n = name.toLowerCase(Locale.US);
        if ("ocs".equals(n)) return 0;
        if ("ods".equals(n)) return 1;
        if ("oas".equals(n)) return 2;
        if ("obs".equals(n)) return 3;
        if ("201".equals(n)) return 4;
        if ("202".equals(n)) return 5;
        return 10;
    }

    /** LAN / 公网并行探测；单个失败只影响那一个格子。 */
    private static void probeAll(List<Endpoint> list) {
        List<Callable<Void>> tasks = new ArrayList<>();
        for (final Endpoint e : list) {
            if (!e.lan.isEmpty()) {
                tasks.add(new Callable<Void>() {
                    @Override
                    public Void call() {
                        long t = System.currentTimeMillis();
                        e.lanOk = probe(e.name, e.lan, true);
                        e.lanMs = (int) (System.currentTimeMillis() - t);
                        Log.i(TAG, "probe " + e.name + " 内网 " + e.lan
                                + " -> " + (e.lanOk ? "OK" : "FAIL") + " " + e.lanMs + "ms");
                        return null;
                    }
                });
            }
            if (!e.pub.isEmpty() && !e.pub.equals(e.lan)) {
                tasks.add(new Callable<Void>() {
                    @Override
                    public Void call() {
                        long t = System.currentTimeMillis();
                        e.pubOk = probe(e.name, e.pub, false);
                        e.pubMs = (int) (System.currentTimeMillis() - t);
                        Log.i(TAG, "probe " + e.name + " 公网 " + e.pub
                                + " -> " + (e.pubOk ? "OK" : "FAIL") + " " + e.pubMs + "ms");
                        return null;
                    }
                });
            }
        }
        if (tasks.isEmpty()) return;

        ExecutorService pool = Executors.newFixedThreadPool(Math.min(8, tasks.size()));
        try {
            List<Future<Void>> futures = pool.invokeAll(tasks, 6, TimeUnit.SECONDS);
            for (Future<Void> f : futures) {
                if (!f.isDone()) f.cancel(true);
            }
        } catch (Exception e) {
            Log.w(TAG, "probe pool interrupted: " + e);
        } finally {
            pool.shutdownNow();
        }
    }

    /**
     * 短超时 HTTP health。OCS 公网首页/health 在反代上会挂，所以 OCS 公网用 /api/net；
     * OCS 内网先 /health，再退 /api/net。其它实例统一 /health。
     */
    private static boolean probe(String name, String base, boolean lan) {
        String[] paths;
        if ("ocs".equalsIgnoreCase(name)) {
            paths = lan ? new String[]{"/health", "/api/net"}
                    : new String[]{"/api/net", "/health"};
        } else {
            paths = new String[]{"/health"};
        }
        int connect = lan ? CONNECT_LAN_MS : CONNECT_PUBLIC_MS;
        int read = lan ? READ_LAN_MS : READ_PUBLIC_MS;
        for (String path : paths) {
            if (httpOk(base + path, connect, read)) return true;
        }
        return false;
    }

    private static boolean httpOk(String url, int connectMs, int readMs) {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(url).openConnection();
            c.setConnectTimeout(connectMs);
            c.setReadTimeout(readMs);
            c.setInstanceFollowRedirects(true);
            c.setUseCaches(false);
            c.setRequestProperty("Accept", "application/json,text/plain,*/*");
            c.setRequestProperty("User-Agent", "ocsTV/1.40");
            int code = c.getResponseCode();
            drain(code >= 400 ? c.getErrorStream() : c.getInputStream());
            return code >= 200 && code < 400;
        } catch (Exception e) {
            return false;
        } finally {
            if (c != null) c.disconnect();
        }
    }

    private static String httpGet(String url, int connectMs, int readMs) throws Exception {
        HttpURLConnection c = null;
        try {
            c = (HttpURLConnection) new URL(url).openConnection();
            c.setConnectTimeout(connectMs);
            c.setReadTimeout(readMs);
            c.setInstanceFollowRedirects(true);
            c.setUseCaches(false);
            c.setRequestProperty("Accept", "application/json");
            c.setRequestProperty("User-Agent", "ocsTV/1.40");
            int code = c.getResponseCode();
            if (code < 200 || code >= 400) {
                drain(c.getErrorStream());
                throw new Exception("HTTP " + code + " " + url);
            }
            return readAll(c.getInputStream());
        } finally {
            if (c != null) c.disconnect();
        }
    }

    private static String readAll(InputStream in) throws Exception {
        if (in == null) return "";
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] buf = new byte[4096];
        int n;
        try {
            while ((n = in.read(buf)) >= 0) {
                out.write(buf, 0, n);
                if (out.size() > 512 * 1024) break;
            }
        } finally {
            try {
                in.close();
            } catch (Exception ignored) {
            }
        }
        return new String(out.toByteArray(), "UTF-8");
    }

    private static void drain(InputStream in) {
        if (in == null) return;
        try {
            byte[] buf = new byte[512];
            int total = 0;
            int n;
            while ((n = in.read(buf)) >= 0 && total < 2048) total += n;
        } catch (Exception ignored) {
        } finally {
            try {
                in.close();
            } catch (Exception ignored) {
            }
        }
    }

    static String clean(String s) {
        if (s == null) return "";
        s = s.trim();
        while (s.endsWith("/")) s = s.substring(0, s.length() - 1);
        if (!s.startsWith("http://") && !s.startsWith("https://")) return "";
        return s;
    }
}
