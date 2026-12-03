package se.serverassistant;

import android.content.Context;
import android.os.Build;

import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.File;
import java.io.InputStreamReader;

/**
 * Away from home: runs the small Tailscale helper that ships inside the app (the same program the PC uses)
 * in "connect" mode. It opens 127.0.0.1:8766 and passes connections through your private network to the server.
 * It never changes the phone's own network or VPN settings.
 */
final class Tailnet {
    interface Listener {
        void onLogin(String url);
        void onUp();
        void onError(String message);
    }

    /** Address the helper listens on. The port is picked fresh each time (a leftover helper can never block it). */
    static volatile String LOCAL = "http://127.0.0.1:8766";
    private static Process PROC;   // the one helper of this app process

    private final Context ctx;
    private final Listener listener;

    Tailnet(Context ctx, Listener l) {
        this.ctx = ctx.getApplicationContext();
        this.listener = l;
    }

    static File helper(Context c) {
        return new File(c.getApplicationInfo().nativeLibraryDir, "libsatailnet.so");
    }

    static boolean available(Context c) {
        return helper(c).exists();
    }

    void start() {
        new Thread(new Runnable() {
            public void run() { run2(); }
        }).start();
    }

    static boolean running() {
        return PROC != null;
    }

    void stop() {
        Process p = PROC;
        PROC = null;
        if (p != null) p.destroy();
    }

    private static int freePort() {
        try {
            java.net.ServerSocket ss = new java.net.ServerSocket(0, 1, java.net.InetAddress.getByName("127.0.0.1"));
            int port = ss.getLocalPort();
            ss.close();
            return port;
        } catch (Exception e) {
            return 18766;
        }
    }

    /** The phone's network interfaces, for the helper (Android stops a plain program from listing them itself).
     *  Only the network Android actually uses for apps is reported as up, and its IPv6 addresses only if that network
     *  has an IPv6 default route: phones carry extra interfaces (for example for calls) with addresses apps can't use,
     *  and Tailscale would otherwise try to reach its sign-in server over IPv6 and fail ("network is unreachable"). */
    /** Name of the interface Android uses for apps' internet right now (for example wlan0 or rmnet_data0), or "". */
    private static String activeIface(Context ctx) {
        try {
            if (Build.VERSION.SDK_INT >= 23) {
                android.net.ConnectivityManager cm = (android.net.ConnectivityManager) ctx.getSystemService(Context.CONNECTIVITY_SERVICE);
                android.net.Network n = cm.getActiveNetwork();
                android.net.LinkProperties lp = n == null ? null : cm.getLinkProperties(n);
                if (lp != null && lp.getInterfaceName() != null) return lp.getInterfaceName();
            }
        } catch (Exception ignored) { }
        return "";
    }

    private static String ifaceSpec(Context ctx) {
        String active = null;
        boolean v6Route = false;
        try {
            if (Build.VERSION.SDK_INT >= 23) {
                android.net.ConnectivityManager cm = (android.net.ConnectivityManager) ctx.getSystemService(Context.CONNECTIVITY_SERVICE);
                android.net.Network n = cm.getActiveNetwork();
                android.net.LinkProperties lp = n == null ? null : cm.getLinkProperties(n);
                if (lp != null) {
                    active = lp.getInterfaceName();
                    for (android.net.RouteInfo r : lp.getRoutes()) {
                        if (r.isDefaultRoute() && r.getGateway() instanceof java.net.Inet6Address) v6Route = true;
                        if (r.isDefaultRoute() && r.getDestination() != null
                                && r.getDestination().getAddress() instanceof java.net.Inet6Address) v6Route = true;
                    }
                }
            }
        } catch (Exception ignored) { }
        StringBuilder sb = new StringBuilder();
        try {
            for (java.util.Enumeration<java.net.NetworkInterface> e = java.net.NetworkInterface.getNetworkInterfaces();
                 e != null && e.hasMoreElements();) {
                java.net.NetworkInterface n = e.nextElement();
                boolean lo = n.isLoopback();
                boolean use = lo || active == null || active.equals(n.getName());
                StringBuilder addrs = new StringBuilder();
                for (java.net.InterfaceAddress a : n.getInterfaceAddresses()) {
                    java.net.InetAddress ia = a.getAddress();
                    if (!lo && active != null && ia instanceof java.net.Inet6Address && !v6Route) continue;
                    String ip = ia.getHostAddress();
                    int pc = ip.indexOf('%');
                    if (pc >= 0) ip = ip.substring(0, pc);
                    if (addrs.length() > 0) addrs.append(',');
                    addrs.append(ip).append('/').append(a.getNetworkPrefixLength());
                }
                if (sb.length() > 0) sb.append(';');
                sb.append(n.getIndex()).append('|').append(n.getName()).append('|').append(Math.max(n.getMTU(), 576))
                  .append('|').append(use && n.isUp() ? 1 : 0).append('|').append(use ? addrs : "");
            }
        } catch (Exception ignored) { }
        return sb.toString();
    }

    private void run2() {
        // already running from earlier (the helper can outlive the screen)
        if (PROC != null && Net.isServer(LOCAL, 1500)) { listener.onUp(); return; }
        stop();   // a helper that is still waiting for sign-in: start over cleanly instead of fighting for the port
        final String listen = "127.0.0.1:" + freePort();
        LOCAL = "http://" + listen;
        final StringBuilder tail = new StringBuilder();
        final StringBuilder diag = new StringBuilder();   // the helper's short "diag:" findings, shown first
        final boolean[] progressed = { false };
        final boolean[] reported = { false };   // true once the watchdog has told the user why it gave up
        new Thread(new Runnable() {   // nothing from the helper for 150 s: stop waiting and say what it last logged
            public void run() {
                try { Thread.sleep(150000); } catch (InterruptedException e) { return; }
                if (!progressed[0] && PROC != null) {
                    String t;
                    synchronized (tail) {
                        t = diag + (tail.length() > 700 ? tail.substring(tail.length() - 700) : tail.toString());
                    }
                    reported[0] = true;
                    listener.onError("Still connecting after 150 seconds. The helper gave no sign-in link and no connection. Its last messages:\n"
                            + (t.length() > 0 ? t : "(none)"));
                    stop();
                }
            }
        }).start();
        try {
            File dir = new File(ctx.getFilesDir(), "tailnet");
            dir.mkdirs();
            String name = "phone-" + Build.MODEL.toLowerCase().replaceAll("[^a-z0-9]+", "-");
            ProcessBuilder pb = new ProcessBuilder(helper(ctx).getPath(), "-mode", "connect", "-dir", dir.getPath(),
                    "-hostname", name, "-remote", ctx.getSharedPreferences("settings", Context.MODE_PRIVATE).getString("tsname", "serverassistant"), "-listen", listen, "-exit-with-parent");
            pb.redirectErrorStream(true);
            pb.environment().put("HOME", dir.getPath());
            pb.environment().put("TMPDIR", ctx.getCacheDir().getPath());
            pb.environment().put("SA_IFACES", ifaceSpec(ctx));
            pb.environment().put("SA_DEFAULT_IF", activeIface(ctx));   // Tailscale on Android learns this only from the app
            pb.environment().put("TS_NO_LOGS_NO_SUPPORT", "true");   // no log uploads to Tailscale: less traffic, clearer log
            // mobile networks often meddle with plain port 80, where Tailscale first tries to reach its sign-in server
            pb.environment().put("TS_FORCE_NOISE_443", "true");
            pb.environment().put("TS_DEBUG_NOISE_DIAL", "true");
            pb.environment().put("SSL_CERT_DIR", "/system/etc/security/cacerts");
            final Process mine = pb.start();
            PROC = mine;
            BufferedReader r = new BufferedReader(new InputStreamReader(mine.getInputStream()));
            String line;
            while ((line = r.readLine()) != null) {
                JSONObject j;
                try { j = new JSONObject(line); } catch (Exception e) {
                    synchronized (tail) {
                        if (line.startsWith("diag:") && diag.length() < 900) { diag.append(line.substring(5).trim()).append('\n'); continue; }
                        if (line.contains("log.tailscale.com") || line.contains("logtail")) continue;   // log-upload noise
                        tail.append(line).append('\n');
                        if (tail.length() > 1500) tail.delete(0, tail.length() - 1500);
                    }
                    continue;
                }
                String state = j.optString("state");
                progressed[0] = true;
                if ("login".equals(state)) listener.onLogin(j.optString("url"));
                else if ("up".equals(state)) listener.onUp();
                else if ("error".equals(state)) { listener.onError(j.optString("error")); return; }
            }
            if (!reported[0]) listener.onError("The connection helper stopped." + (tail.length() > 0 ? "\n" + tail : ""));
        } catch (Exception e) {
            if (!reported[0]) listener.onError("Could not start the connection helper: " + e.getMessage());
        }
    }
}
