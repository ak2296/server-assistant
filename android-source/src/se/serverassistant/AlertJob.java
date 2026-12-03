package se.serverassistant;

import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.job.JobInfo;
import android.app.job.JobParameters;
import android.app.job.JobScheduler;
import android.app.job.JobService;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.SharedPreferences;
import android.os.Build;

import org.json.JSONArray;
import org.json.JSONObject;

import java.net.HttpURLConnection;
import java.net.URL;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.TimeUnit;

/**
 * Every half hour Android lets the app ask the server for news (a download finished, new albums, subtitles, a full
 * drive, the weekly summary) and shows each as a notification. At home it asks the server directly. Away from home it
 * starts the private-network connection only about every two hours, to save battery, and stops it again afterwards.
 */
public class AlertJob extends JobService {
    static final int ID = 7101;
    private static final String CHANNEL = "news";
    private static final long AWAY_EVERY_MS = 2 * 3600 * 1000L;

    static void schedule(Context c) {
        JobScheduler js = (JobScheduler) c.getSystemService(Context.JOB_SCHEDULER_SERVICE);
        if (js == null) return;
        for (JobInfo j : js.getAllPendingJobs()) if (j.getId() == ID) return;   // already planned: keep its timing
        js.schedule(new JobInfo.Builder(ID, new ComponentName(c, AlertJob.class))
                .setRequiredNetworkType(JobInfo.NETWORK_TYPE_ANY)
                .setPeriodic(30 * 60 * 1000L)
                .setPersisted(true)
                .build());
    }

    @Override
    public boolean onStartJob(final JobParameters params) {
        new Thread(new Runnable() {
            public void run() {
                try { check(getApplicationContext()); } catch (Exception ignored) { }
                jobFinished(params, false);
            }
        }).start();
        return true;
    }

    @Override
    public boolean onStopJob(JobParameters params) { return true; }

    static void check(Context ctx) throws Exception {
        SharedPreferences prefs = ctx.getSharedPreferences("settings", Context.MODE_PRIVATE);
        String home = prefs.getString("server", null);
        String base = null;
        Tailnet started = null;
        if (home != null && Net.isServer(home, 2500)) base = home;
        else if (Tailnet.running() && Net.isServer(Tailnet.LOCAL, 1500)) base = Tailnet.LOCAL;
        else if (prefs.getBoolean("away", false) && Tailnet.available(ctx) && !MainActivity.visible
                && System.currentTimeMillis() - prefs.getLong("alertsAwayAt", 0) > AWAY_EVERY_MS) {
            prefs.edit().putLong("alertsAwayAt", System.currentTimeMillis()).apply();
            final CountDownLatch up = new CountDownLatch(1);
            final boolean[] ok = { false };
            started = new Tailnet(ctx, new Tailnet.Listener() {
                public void onLogin(String url) { up.countDown(); }          // needs signing in: only the app can do that
                public void onUp() { ok[0] = true; up.countDown(); }
                public void onError(String message) { up.countDown(); }
            });
            started.start();
            up.await(120, TimeUnit.SECONDS);
            if (ok[0]) base = Tailnet.LOCAL;
        }
        try {
            if (base != null) fetch(ctx, prefs, base);
        } finally {
            if (started != null && !MainActivity.visible) started.stop();
        }
    }

    private static void fetch(Context ctx, SharedPreferences prefs, String base) throws Exception {
        long after = prefs.getLong("alertId", -1);
        HttpURLConnection c = (HttpURLConnection) new URL(base + "/api/alerts?after=" + after).openConnection();
        c.setConnectTimeout(5000);
        c.setReadTimeout(10000);
        try {
            if (c.getResponseCode() != 200) return;
            JSONObject j = new JSONObject(Net.readAll(c.getInputStream()));
            JSONArray list = j.optJSONArray("alerts");
            long last = j.optLong("last", after);
            if (after >= 0 && list != null) {
                for (int i = 0; i < list.length(); i++) {
                    JSONObject a = list.getJSONObject(i);
                    show(ctx, (int) a.optLong("id"), a.optString("title"), a.optString("body"));
                    last = Math.max(last, a.optLong("id"));
                }
            }
            prefs.edit().putLong("alertId", last).apply();
        } finally {
            c.disconnect();
        }
    }

    @SuppressWarnings("deprecation")
    private static void show(Context ctx, int id, String title, String body) {
        NotificationManager nm = (NotificationManager) ctx.getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm == null) return;
        Notification.Builder b;
        if (Build.VERSION.SDK_INT >= 26) {
            if (nm.getNotificationChannel(CHANNEL) == null)
                nm.createNotificationChannel(new NotificationChannel(CHANNEL, "Server news", NotificationManager.IMPORTANCE_DEFAULT));
            b = new Notification.Builder(ctx, CHANNEL);
        } else {
            b = new Notification.Builder(ctx);
        }
        Intent open = new Intent(ctx, MainActivity.class).addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
        int flags = PendingIntent.FLAG_UPDATE_CURRENT | (Build.VERSION.SDK_INT >= 23 ? PendingIntent.FLAG_IMMUTABLE : 0);
        b.setSmallIcon(R.drawable.ic_notify)
         .setContentTitle(title)
         .setContentText(body)
         .setStyle(new Notification.BigTextStyle().bigText(body))
         .setColor(0xFFE5A00D)
         .setAutoCancel(true)
         .setContentIntent(PendingIntent.getActivity(ctx, 0, open, flags));
        nm.notify(id, b.build());
    }
}
