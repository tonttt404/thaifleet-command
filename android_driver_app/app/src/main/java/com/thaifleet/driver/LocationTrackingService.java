package com.thaifleet.driver;

import android.Manifest;
import android.app.AlarmManager;
import android.app.Notification;
import android.app.NotificationChannel;
import android.app.NotificationManager;
import android.app.PendingIntent;
import android.app.Service;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.RestrictionsManager;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.content.pm.ServiceInfo;
import android.location.Location;
import android.location.LocationListener;
import android.location.LocationManager;
import android.media.RingtoneManager;
import android.net.ConnectivityManager;
import android.net.Network;
import android.net.NetworkCapabilities;
import android.net.NetworkRequest;
import android.os.BatteryManager;
import android.os.Build;
import android.os.Bundle;
import android.os.CancellationSignal;
import android.os.Handler;
import android.os.IBinder;
import android.os.Looper;
import android.os.PowerManager;
import android.os.SystemClock;
import android.os.VibrationEffect;
import android.os.Vibrator;
import android.provider.Settings;

import androidx.annotation.NonNull;
import androidx.annotation.Nullable;
import androidx.core.app.ActivityCompat;
import androidx.core.app.NotificationCompat;

import org.json.JSONArray;
import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.Locale;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public class LocationTrackingService extends Service implements LocationListener {

    public static final String PREFS_NAME = "thaifleet_driver_prefs";
    public static final String ACTION_START = "com.thaifleet.driver.START_TRACKING";
    public static final String ACTION_STOP = "com.thaifleet.driver.STOP_TRACKING";
    public static final String ACTION_PING_NOW = "com.thaifleet.driver.PING_NOW";
    public static final String ACTION_DOZE_HEARTBEAT = "com.thaifleet.driver.DOZE_HEARTBEAT";

    public static final String BROADCAST_TELEMETRY = "com.thaifleet.driver.TELEMETRY_UPDATE";
    public static final String BROADCAST_COMMAND = "com.thaifleet.driver.REMOTE_COMMAND";

    private static final String CHANNEL_TRACKING = "thaifleet_gps_tracking";
    private static final String CHANNEL_ALERT = "thaifleet_urgent_alerts";
    private static final int NOTIF_ID_TRACKING = 7001;
    private static final int MAX_OFFLINE_QUEUE = 400;
    private static final String SERVICE_APP_VERSION = "2.7.1";
    public static final String PORTAL_URL_ENDPOINT = "https://roman-try.pages.dev/live_public_url.txt";
    private static volatile long lastPortalSyncMs = 0L;

    public static volatile boolean isRunning = false;
    public static volatile double lastLat = 0.0;
    public static volatile double lastLng = 0.0;
    public static volatile float lastSpeedKmh = 0f;
    public static volatile float lastAccuracyM = 0f;
    public static volatile long lastUpdateEpoch = 0L;
    public static volatile int queuedCount = 0;
    public static volatile int consecutiveUploadFailures = 0;
    public static volatile String lastCellDisplay = "";

    private LocationManager locationManager;
    private PowerManager.WakeLock wakeLock;
    private final ExecutorService netExec = Executors.newSingleThreadExecutor();
    private final Handler heartbeatHandler = new Handler(Looper.getMainLooper());
    private BleFleetRelay bleRelay;
    private long lastUploadMs = 0L;
    private long lastBleScanMs = 0L;
    private long lastNotifUpdateMs = 0L;
    private int lastNotifBatPct = -2;
    private volatile int liveBatteryPct = -1;
    private volatile int liveIsCharging = 0;
    private boolean receiversRegistered = false;
    private ConnectivityManager.NetworkCallback networkCallback;

    private final BroadcastReceiver systemStateReceiver = new BroadcastReceiver() {
        @Override
        public void onReceive(Context context, Intent intent) {
            if (intent == null) return;
            String act = intent.getAction();
            if (Intent.ACTION_BATTERY_CHANGED.equals(act)) {
                int level = intent.getIntExtra(BatteryManager.EXTRA_LEVEL, -1);
                int scale = intent.getIntExtra(BatteryManager.EXTRA_SCALE, 100);
                int status = intent.getIntExtra(BatteryManager.EXTRA_STATUS, -1);
                if (level >= 0 && scale > 0) {
                    int pct = Math.max(0, Math.min(100, Math.round((level * 100f) / scale)));
                    liveBatteryPct = pct;
                }
                liveIsCharging = (status == BatteryManager.BATTERY_STATUS_CHARGING || status == BatteryManager.BATTERY_STATUS_FULL) ? 1 : 0;
            } else if (Intent.ACTION_POWER_CONNECTED.equals(act)) {
                liveIsCharging = 1;
                if (isRunning) netExec.execute(() -> sendHeartbeatNow());
            } else if (Intent.ACTION_POWER_DISCONNECTED.equals(act)) {
                liveIsCharging = 0;
                if (isRunning) netExec.execute(() -> sendHeartbeatNow());
            } else if (LocationManager.PROVIDERS_CHANGED_ACTION.equals(act)) {
                if (!isRunning) return;
                if (isGpsEnabledNow()) {
                    attachLocationListeners();
                    updateNotification("🟢 สัญญาณ GPS กลับมาปกติแล้ว กำลังส่งพิกัด...");
                    pushBestKnownLocation(true);
                    netExec.execute(() -> sendHeartbeatNow());
                } else {
                    notifyGpsTurnedOff();
                }
            }
        }
    };

    private final Runnable heartbeatRunnable = new Runnable() {
        @Override
        public void run() {
            if (!isRunning) return;
            pushBestKnownLocation(false);
            runBleMeshStep();
            heartbeatHandler.postDelayed(this, 15000);
        }
    };

    @Override
    public void onCreate() {
        super.onCreate();
        locationManager = (LocationManager) getSystemService(Context.LOCATION_SERVICE);
        bleRelay = new BleFleetRelay(this, payload -> netExec.execute(() -> postBleRelayToServer(payload)));
        createNotificationChannels();
    }

    @Override
    public int onStartCommand(Intent intent, int flags, int startId) {
        String action = intent != null ? intent.getAction() : ACTION_START;
        if (ACTION_STOP.equals(action)) {
            saveTrackingActive(false);
            stopTracking();
            stopSelf();
            return START_NOT_STICKY;
        }
        if (ACTION_PING_NOW.equals(action) || ACTION_DOZE_HEARTBEAT.equals(action)) {
            if (!isRunning) {
                startForegroundSafe("กำลังรักษาสัญญาณ GPS ต่อเนื่อง...");
                startTracking();
            } else {
                ensureWakeLockHeld();
                if (isGpsEnabledNow()) attachLocationListeners();
            }
            scheduleNextDozeHeartbeat();
            pushBestKnownLocation(true);
            runBleMeshStep(ACTION_PING_NOW.equals(action));
            netExec.execute(this::sendHeartbeatNow);
            return START_STICKY;
        }

        saveTrackingActive(true);
        startForegroundSafe("กำลังเปิดระบบติดตาม GPS เบื้องหลัง...");
        startTracking();
        scheduleNextDozeHeartbeat();
        return START_STICKY;
    }

    private void saveTrackingActive(boolean active) {
        getSharedPreferences(PREFS_NAME, MODE_PRIVATE).edit().putBoolean("tracking_active", active).apply();
    }

    private void createNotificationChannels() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            NotificationManager nm = getSystemService(NotificationManager.class);
            if (nm == null) return;

            NotificationChannel chTrack = new NotificationChannel(
                    CHANNEL_TRACKING,
                    "ติดตามตำแหน่ง GPS ขนส่ง",
                    NotificationManager.IMPORTANCE_LOW
            );
            chTrack.setDescription("แสดงสถานะการส่งพิกัด GPS เบื้องหลังสำหรับพนักงานขับรถ");
            nm.createNotificationChannel(chTrack);

            NotificationChannel chAlert = new NotificationChannel(
                    CHANNEL_ALERT,
                    "คำสั่งด่วนจากศูนย์ควบคุม",
                    NotificationManager.IMPORTANCE_HIGH
            );
            chAlert.enableVibration(true);
            chAlert.setDescription("แจ้งเตือนคำสั่งงานและข้อความด่วนจากผู้ดูแลระบบ");
            nm.createNotificationChannel(chAlert);
        }
    }

    private Notification buildTrackingNotification(String text) {
        Intent openIntent = new Intent(this, MainActivity.class);
        openIntent.setFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        PendingIntent pi = PendingIntent.getActivity(
                this, 0, openIntent,
                PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
        );

        return new NotificationCompat.Builder(this, CHANNEL_TRACKING)
                .setContentTitle("ThaiFleet GPS กำลังทำงานเบื้องหลัง")
                .setContentText(text)
                .setSmallIcon(android.R.drawable.ic_menu_mylocation)
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .setContentIntent(pi)
                .setForegroundServiceBehavior(NotificationCompat.FOREGROUND_SERVICE_IMMEDIATE)
                .build();
    }

    private void startForegroundSafe(String text) {
        Notification notif = buildTrackingNotification(text);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            startForeground(NOTIF_ID_TRACKING, notif, ServiceInfo.FOREGROUND_SERVICE_TYPE_LOCATION);
        } else {
            startForeground(NOTIF_ID_TRACKING, notif);
        }
    }

    private void updateNotification(String text) {
        updateNotification(text, true);
    }

    private void updateNotification(String text, boolean force) {
        long now = System.currentTimeMillis();
        if (!force && (now - lastNotifUpdateMs) < 20_000L) {
            return;
        }
        lastNotifUpdateMs = now;
        NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm != null) {
            nm.notify(NOTIF_ID_TRACKING, buildTrackingNotification(text));
        }
    }

    private void ensureWakeLockHeld() {
        try {
            PowerManager pm = (PowerManager) getSystemService(Context.POWER_SERVICE);
            if (pm != null) {
                if (wakeLock == null) {
                    wakeLock = pm.newWakeLock(PowerManager.PARTIAL_WAKE_LOCK, "ThaiFleet::GpsWakeLock");
                }
                if (!wakeLock.isHeld()) {
                    wakeLock.acquire(12 * 60 * 60 * 1000L);
                }
            }
        } catch (Exception ignored) {}
    }

    private void attachLocationListeners() {
        if (locationManager == null) return;
        if (ActivityCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED
                && ActivityCompat.checkSelfPermission(this, Manifest.permission.ACCESS_COARSE_LOCATION) != PackageManager.PERMISSION_GRANTED) {
            return;
        }
        try {
            if (locationManager.isProviderEnabled(LocationManager.GPS_PROVIDER)) {
                locationManager.requestLocationUpdates(LocationManager.GPS_PROVIDER, 6000L, 0f, this, Looper.getMainLooper());
            }
        } catch (Exception ignored) {}
        try {
            if (locationManager.isProviderEnabled(LocationManager.NETWORK_PROVIDER)) {
                locationManager.requestLocationUpdates(LocationManager.NETWORK_PROVIDER, 15000L, 0f, this, Looper.getMainLooper());
            }
        } catch (Exception ignored) {}
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            try {
                if (locationManager.isProviderEnabled(LocationManager.FUSED_PROVIDER)) {
                    locationManager.requestLocationUpdates(LocationManager.FUSED_PROVIDER, 10000L, 0f, this, Looper.getMainLooper());
                }
            } catch (Exception ignored) {}
        }
    }

    private void registerSystemObservers() {
        if (!receiversRegistered) {
            try {
                IntentFilter f = new IntentFilter();
                f.addAction(Intent.ACTION_BATTERY_CHANGED);
                f.addAction(Intent.ACTION_POWER_CONNECTED);
                f.addAction(Intent.ACTION_POWER_DISCONNECTED);
                f.addAction(LocationManager.PROVIDERS_CHANGED_ACTION);
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
                    registerReceiver(systemStateReceiver, f, Context.RECEIVER_NOT_EXPORTED);
                } else {
                    registerReceiver(systemStateReceiver, f);
                }
                receiversRegistered = true;
            } catch (Exception ignored) {}
        }
        if (networkCallback == null) {
            try {
                ConnectivityManager cm = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
                if (cm != null) {
                    networkCallback = new ConnectivityManager.NetworkCallback() {
                        @Override
                        public void onAvailable(@NonNull Network network) {
                            if (isRunning) {
                                heartbeatHandler.post(() -> runBleMeshStep(false));
                                netExec.execute(() -> {
                                    flushOfflineQueueOnly();
                                    sendHeartbeatNow();
                                });
                            }
                        }

                        @Override
                        public void onLost(@NonNull Network network) {
                            if (isRunning) {
                                // Start offline BLE beacon immediately when internet drops!
                                heartbeatHandler.postDelayed(() -> runBleMeshStep(false), 600L);
                            }
                        }
                    };
                    NetworkRequest req = new NetworkRequest.Builder()
                            .addCapability(NetworkCapabilities.NET_CAPABILITY_INTERNET)
                            .build();
                    cm.registerNetworkCallback(req, networkCallback);
                }
            } catch (Exception ignored) {}
        }
    }

    private void unregisterSystemObservers() {
        if (receiversRegistered) {
            try {
                unregisterReceiver(systemStateReceiver);
            } catch (Exception ignored) {}
            receiversRegistered = false;
        }
        if (networkCallback != null) {
            try {
                ConnectivityManager cm = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
                if (cm != null) cm.unregisterNetworkCallback(networkCallback);
            } catch (Exception ignored) {}
            networkCallback = null;
        }
    }

    private void startTracking() {
        if (isRunning) return;
        isRunning = true;

        ensureWakeLockHeld();
        registerSystemObservers();
        attachLocationListeners();
        runBleMeshStep(true);

        heartbeatHandler.removeCallbacks(heartbeatRunnable);
        heartbeatHandler.postDelayed(heartbeatRunnable, 3000);
    }

    private void scheduleNextDozeHeartbeat() {
        scheduleDozeHeartbeatIn(35_000L);
    }

    private void scheduleDozeHeartbeatIn(long delayMs) {
        try {
            AlarmManager am = (AlarmManager) getSystemService(Context.ALARM_SERVICE);
            if (am == null) return;
            Intent i = new Intent(this, LocationTrackingService.class);
            i.setAction(ACTION_DOZE_HEARTBEAT);
            PendingIntent pi;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                pi = PendingIntent.getForegroundService(
                        this, 7099, i,
                        PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
                );
            } else {
                pi = PendingIntent.getService(
                        this, 7099, i,
                        PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE
                );
            }
            long triggerAt = SystemClock.elapsedRealtime() + Math.max(2_000L, delayMs);
            boolean canExact = Build.VERSION.SDK_INT < Build.VERSION_CODES.S || am.canScheduleExactAlarms();
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M && canExact) {
                am.setExactAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, triggerAt, pi);
            } else if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                am.setAndAllowWhileIdle(AlarmManager.ELAPSED_REALTIME_WAKEUP, triggerAt, pi);
            } else {
                am.set(AlarmManager.ELAPSED_REALTIME_WAKEUP, triggerAt, pi);
            }
        } catch (Exception ignored) {}
    }

    private void cancelDozeHeartbeat() {
        try {
            AlarmManager am = (AlarmManager) getSystemService(Context.ALARM_SERVICE);
            if (am == null) return;
            Intent i = new Intent(this, LocationTrackingService.class);
            i.setAction(ACTION_DOZE_HEARTBEAT);
            PendingIntent pi = Build.VERSION.SDK_INT >= Build.VERSION_CODES.O
                    ? PendingIntent.getForegroundService(this, 7099, i, PendingIntent.FLAG_NO_CREATE | PendingIntent.FLAG_IMMUTABLE)
                    : PendingIntent.getService(this, 7099, i, PendingIntent.FLAG_NO_CREATE | PendingIntent.FLAG_IMMUTABLE);
            if (pi != null) am.cancel(pi);
        } catch (Exception ignored) {}
    }

    @Override
    public void onTaskRemoved(Intent rootIntent) {
        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        if (prefs.getBoolean("tracking_active", false) && !prefs.getString("driver_token", "").isEmpty()) {
            scheduleDozeHeartbeatIn(3_000L);
        }
        super.onTaskRemoved(rootIntent);
    }

    private void sendHeartbeatNow() {
        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        String serverUrl = prefs.getString("server_url", "").replaceAll("/+$", "");
        String token = prefs.getString("driver_token", "");
        if (serverUrl.isEmpty() || token.isEmpty()) return;
        try {
            int[] bat = readBatteryInfo();
            CellTowerReader.CellTowerInfo cell = CellTowerReader.readServingCell(this);
            lastCellDisplay = cell.toDisplayString();
            JSONObject hb = new JSONObject();
            hb.put("gps_enabled", isGpsEnabledNow() ? 1 : 0);
            hb.put("battery_pct", bat[0]);
            hb.put("is_charging", bat[1]);
            hb.put("network_type", readNetworkType());
            hb.put("device_model", Build.MANUFACTURER + " " + Build.MODEL);
            hb.put("device_os", "Android " + Build.VERSION.RELEASE);
            hb.put("app_version", SERVICE_APP_VERSION);
            if (cell.isValid()) {
                hb.put("cell_radio", cell.radio);
                hb.put("cell_mcc", cell.mcc);
                hb.put("cell_mnc", cell.mnc);
                hb.put("cell_lac", cell.lac);
                hb.put("cell_cid", cell.cid);
                hb.put("cell_dbm", cell.dbm);
                hb.put("cell_operator", cell.operator);
            }
            if (lastLat != 0.0 && lastLng != 0.0) {
                hb.put("lat", lastLat);
                hb.put("lng", lastLng);
            }
            String resp = postJson(serverUrl + "/api/driver/heartbeat", token, hb.toString());
            if (resp == null) {
                String freshUrl = refreshServerUrlFromPortal(this, false);
                if (freshUrl != null && !freshUrl.equals(serverUrl)) {
                    serverUrl = freshUrl;
                    resp = postJson(serverUrl + "/api/driver/heartbeat", token, hb.toString());
                }
            }
            if (resp != null) {
                consecutiveUploadFailures = 0;
                handleCommandsFromResponse(resp, serverUrl, token);
            } else {
                consecutiveUploadFailures++;
                if (consecutiveUploadFailures >= 2) heartbeatHandler.post(() -> runBleMeshStep(false));
            }
        } catch (Exception ignored) {}
    }

    private void stopTracking() {
        isRunning = false;
        cancelDozeHeartbeat();
        unregisterSystemObservers();
        if (bleRelay != null) bleRelay.shutdown();
        heartbeatHandler.removeCallbacks(heartbeatRunnable);
        try {
            if (locationManager != null) locationManager.removeUpdates(this);
        } catch (Exception ignored) {}
        try {
            if (wakeLock != null && wakeLock.isHeld()) wakeLock.release();
            wakeLock = null;
        } catch (Exception ignored) {}
    }

    private void pushBestKnownLocation(boolean force) {
        if (!isGpsEnabledNow()) {
            // Even when GPS is OFF, keep sending heartbeats every 15s so remote FORCE_GPS_ON commands arrive immediately!
            netExec.execute(this::sendHeartbeatNow);
            return;
        }
        if (ActivityCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED
                && ActivityCompat.checkSelfPermission(this, Manifest.permission.ACCESS_COARSE_LOCATION) != PackageManager.PERMISSION_GRANTED) {
            netExec.execute(this::sendHeartbeatNow);
            return;
        }
        // On Android 11+ (API 30+), actively request a fresh current fix if last fix is older than 40s
        long nowSec = System.currentTimeMillis() / 1000L;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.R && isGpsEnabledNow() && (force || (nowSec - lastUpdateEpoch) > 40L)) {
            try {
                String provider = locationManager.isProviderEnabled(LocationManager.GPS_PROVIDER)
                        ? LocationManager.GPS_PROVIDER
                        : (locationManager.isProviderEnabled(LocationManager.NETWORK_PROVIDER) ? LocationManager.NETWORK_PROVIDER : null);
                if (provider != null) {
                    CancellationSignal cs = new CancellationSignal();
                    heartbeatHandler.postDelayed(cs::cancel, 8000L);
                    locationManager.getCurrentLocation(provider, cs, getMainExecutor(), loc -> {
                        if (loc != null) {
                            handleNewLocation(loc, true);
                        } else {
                            fallbackPushLastKnown(force);
                        }
                    });
                    return;
                }
            } catch (Exception ignored) {}
        }
        fallbackPushLastKnown(force);
    }

    private void fallbackPushLastKnown(boolean force) {
        if (ActivityCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED
                && ActivityCompat.checkSelfPermission(this, Manifest.permission.ACCESS_COARSE_LOCATION) != PackageManager.PERMISSION_GRANTED) {
            return;
        }
        Location best = null;
        try {
            Location g = locationManager.getLastKnownLocation(LocationManager.GPS_PROVIDER);
            Location n = locationManager.getLastKnownLocation(LocationManager.NETWORK_PROVIDER);
            if (g != null && n != null) {
                best = g.getTime() >= n.getTime() ? g : n;
            } else {
                best = g != null ? g : n;
            }
        } catch (Exception ignored) {}

        if (best != null) {
            handleNewLocation(best, force);
        } else {
            netExec.execute(this::sendHeartbeatNow);
        }
    }

    @Override
    public void onLocationChanged(@NonNull Location location) {
        handleNewLocation(location, false);
    }

    private void handleNewLocation(Location loc, boolean force) {
        long nowMs = System.currentTimeMillis();
        if (!force && (nowMs - lastUploadMs) < 4000L) {
            return;
        }
        lastUploadMs = nowMs;

        double lat = loc.getLatitude();
        double lng = loc.getLongitude();
        float speedKmh = loc.hasSpeed() ? (loc.getSpeed() * 3.6f) : 0f;
        float bearing = loc.hasBearing() ? loc.getBearing() : 0f;
        float acc = loc.hasAccuracy() ? loc.getAccuracy() : 15f;
        boolean isMock = false;
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            isMock = loc.isMock();
        } else {
            isMock = loc.isFromMockProvider();
        }

        int[] bat = readBatteryInfo();
        lastLat = lat;
        lastLng = lng;
        lastSpeedKmh = speedKmh;
        lastAccuracyM = acc;
        lastUpdateEpoch = nowMs / 1000L;

        String batLabel = bat[0] >= 0 ? (bat[0] + "%" + (bat[1] == 1 ? "⚡" : "")) : "N/A";
        String infoText = String.format(Locale.US, "ความเร็ว %.0f กม./ชม. · พิกัด %.4f, %.4f · แบต %s", speedKmh, lat, lng, batLabel);
        boolean batChanged = (bat[0] != lastNotifBatPct);
        if (batChanged) lastNotifBatPct = bat[0];
        updateNotification(infoText, batChanged);

        JSONObject pt = new JSONObject();
        try {
            CellTowerReader.CellTowerInfo cell = CellTowerReader.readServingCell(this);
            lastCellDisplay = cell.toDisplayString();
            pt.put("lat", lat);
            pt.put("lng", lng);
            pt.put("speed_kmh", Math.round(speedKmh * 10.0) / 10.0);
            pt.put("bearing", Math.round(bearing * 10.0) / 10.0);
            pt.put("accuracy_m", Math.round(acc * 10.0) / 10.0);
            pt.put("battery_pct", bat[0]);
            pt.put("is_charging", bat[1]);
            pt.put("is_mock", isMock ? 1 : 0);
            pt.put("gps_enabled", isGpsEnabledNow() ? 1 : 0);
            pt.put("device_model", Build.MANUFACTURER + " " + Build.MODEL);
            pt.put("device_os", "Android " + Build.VERSION.RELEASE);
            pt.put("app_version", SERVICE_APP_VERSION);
            pt.put("network_type", readNetworkType());
            if (cell.isValid()) {
                pt.put("cell_radio", cell.radio);
                pt.put("cell_mcc", cell.mcc);
                pt.put("cell_mnc", cell.mnc);
                pt.put("cell_lac", cell.lac);
                pt.put("cell_cid", cell.cid);
                pt.put("cell_dbm", cell.dbm);
                pt.put("cell_operator", cell.operator);
            }
            Bundle mdm = readMdmBundle();
            pt.put("mdm_managed", (mdm != null && !mdm.isEmpty()) ? 1 : 0);
            pt.put("mdm_asset_tag", mdm != null ? mdm.getString("mdm_asset_tag", "") : "");
            pt.put("recorded_at", nowMs / 1000.0);
        } catch (Exception ignored) {}

        Intent bcast = new Intent(BROADCAST_TELEMETRY);
        bcast.putExtra("json", pt.toString());
        bcast.setPackage(getPackageName());
        sendBroadcast(bcast);

        netExec.execute(() -> enqueueAndFlush(pt));
    }

    /**
     * Cross-OEM accurate battery reader (fixes frozen sticky ACTION_BATTERY_CHANGED on vivo / Xiaomi / Android 14-16 Doze).
     * Priority:
     *   1) Hardware BatteryManager.BATTERY_PROPERTY_CAPACITY + BatteryManager.isCharging()
     *   2) Live registered BroadcastReceiver (systemStateReceiver)
     *   3) Sticky ACTION_BATTERY_CHANGED fallback
     * Returns {-1, 0} if genuinely unreadable rather than faking 100%.
     */
    private int[] readBatteryInfo() {
        int pct = -1;
        int charging = liveIsCharging;
        try {
            BatteryManager bm = (BatteryManager) getSystemService(Context.BATTERY_SERVICE);
            if (bm != null) {
                int hwCap = bm.getIntProperty(BatteryManager.BATTERY_PROPERTY_CAPACITY);
                if (hwCap >= 0 && hwCap <= 100) {
                    pct = hwCap;
                }
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
                    charging = bm.isCharging() ? 1 : 0;
                }
            }
        } catch (Exception ignored) {}

        if (pct < 0 && liveBatteryPct >= 0 && liveBatteryPct <= 100) {
            pct = liveBatteryPct;
        }

        if (pct < 0) {
            try {
                Intent batIntent = registerReceiver(null, new IntentFilter(Intent.ACTION_BATTERY_CHANGED));
                if (batIntent != null) {
                    int level = batIntent.getIntExtra(BatteryManager.EXTRA_LEVEL, -1);
                    int scale = batIntent.getIntExtra(BatteryManager.EXTRA_SCALE, 100);
                    int status = batIntent.getIntExtra(BatteryManager.EXTRA_STATUS, -1);
                    if (level >= 0 && scale > 0) {
                        pct = Math.max(0, Math.min(100, Math.round((level * 100f) / scale)));
                    }
                    if (status == BatteryManager.BATTERY_STATUS_CHARGING || status == BatteryManager.BATTERY_STATUS_FULL) {
                        charging = 1;
                    }
                }
            } catch (Exception ignored) {}
        }

        if (pct >= 0) {
            liveBatteryPct = pct;
        }
        return new int[]{pct, charging};
    }

    public static String refreshServerUrlFromPortal(Context ctx, boolean force) {
        long now = System.currentTimeMillis();
        if (!force && (now - lastPortalSyncMs) < 45000L) {
            return null;
        }
        lastPortalSyncMs = now;
        HttpURLConnection conn = null;
        try {
            conn = (HttpURLConnection) new URL(PORTAL_URL_ENDPOINT + "?t=" + now).openConnection();
            conn.setRequestMethod("GET");
            conn.setConnectTimeout(6000);
            conn.setReadTimeout(6000);
            conn.setUseCaches(false);
            conn.setRequestProperty("Cache-Control", "no-cache");
            if (conn.getResponseCode() == 200) {
                BufferedReader br = new BufferedReader(new InputStreamReader(conn.getInputStream(), StandardCharsets.UTF_8));
                StringBuilder sb = new StringBuilder();
                String line;
                while ((line = br.readLine()) != null) sb.append(line);
                br.close();
                String fresh = sb.toString().trim().replaceAll("/+$", "");
                if (fresh.startsWith("https://") && fresh.length() > 15 && fresh.length() < 200 && !fresh.contains("<") && !fresh.contains(" ")) {
                    SharedPreferences prefs = ctx.getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
                    String current = prefs.getString("server_url", "").trim().replaceAll("/+$", "");
                    if (!fresh.equals(current)) {
                        prefs.edit().putString("server_url", fresh).apply();
                    }
                    return fresh;
                }
            }
        } catch (Exception ignored) {
        } finally {
            if (conn != null) conn.disconnect();
        }
        return null;
    }

    private synchronized void flushOfflineQueueOnly() {
        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        String serverUrl = prefs.getString("server_url", "").replaceAll("/+$", "");
        String token = prefs.getString("driver_token", "");
        if (serverUrl.isEmpty() || token.isEmpty()) return;
        try {
            JSONArray queue = new JSONArray(prefs.getString("offline_gps_queue", "[]"));
            if (queue.length() == 0) return;
            JSONObject body = new JSONObject();
            body.put("points", queue);
            String resp = postJson(serverUrl + "/api/driver/telemetry/batch", token, body.toString());
            if (resp == null) {
                String freshUrl = refreshServerUrlFromPortal(this, false);
                if (freshUrl != null && !freshUrl.equals(serverUrl)) {
                    serverUrl = freshUrl;
                    resp = postJson(serverUrl + "/api/driver/telemetry/batch", token, body.toString());
                }
            }
            if (resp != null) {
                prefs.edit().putString("offline_gps_queue", "[]").apply();
                queuedCount = 0;
                consecutiveUploadFailures = 0;
                handleCommandsFromResponse(resp, serverUrl, token);
            }
        } catch (Exception ignored) {}
    }

    private synchronized void enqueueAndFlush(JSONObject newPoint) {
        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        String serverUrl = prefs.getString("server_url", "").replaceAll("/+$", "");
        String token = prefs.getString("driver_token", "");

        JSONArray queue;
        try {
            queue = new JSONArray(prefs.getString("offline_gps_queue", "[]"));
        } catch (Exception e) {
            queue = new JSONArray();
        }
        queue.put(newPoint);
        while (queue.length() > MAX_OFFLINE_QUEUE) {
            queue.remove(0);
        }
        queuedCount = queue.length();

        if (serverUrl.isEmpty() || token.isEmpty()) {
            prefs.edit().putString("offline_gps_queue", queue.toString()).apply();
            return;
        }

        try {
            JSONObject body = new JSONObject();
            body.put("points", queue);
            String resp = postJson(serverUrl + "/api/driver/telemetry/batch", token, body.toString());
            if (resp == null && consecutiveUploadFailures >= 1) {
                // Auto-discover latest live tunnel URL from permanent Cloudflare Pages portal
                String freshUrl = refreshServerUrlFromPortal(this, false);
                if (freshUrl != null && !freshUrl.equals(serverUrl)) {
                    serverUrl = freshUrl;
                    resp = postJson(serverUrl + "/api/driver/telemetry/batch", token, body.toString());
                }
            }
            if (resp != null) {
                prefs.edit().putString("offline_gps_queue", "[]").apply();
                queuedCount = 0;
                consecutiveUploadFailures = 0;
                if (bleRelay != null) bleRelay.stopOfflineBeacon();
                handleCommandsFromResponse(resp, serverUrl, token);
                return;
            }
        } catch (Exception ignored) {}

        consecutiveUploadFailures++;
        // Keep buffered offline if network fails and activate BLE Offline Beacon after 2 failed tries
        prefs.edit().putString("offline_gps_queue", queue.toString()).apply();
        if (consecutiveUploadFailures >= 2) {
            heartbeatHandler.post(this::runBleMeshStep);
        }
    }

    private void pollCommandsOnly() {
        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        String serverUrl = prefs.getString("server_url", "").replaceAll("/+$", "");
        String token = prefs.getString("driver_token", "");
        if (serverUrl.isEmpty() || token.isEmpty()) return;
        try {
            HttpURLConnection conn = (HttpURLConnection) new URL(serverUrl + "/api/driver/commands").openConnection();
            conn.setRequestMethod("GET");
            conn.setConnectTimeout(6000);
            conn.setReadTimeout(6000);
            conn.setRequestProperty("X-Driver-Token", token);
            if (conn.getResponseCode() == 200) {
                BufferedReader br = new BufferedReader(new InputStreamReader(conn.getInputStream(), StandardCharsets.UTF_8));
                StringBuilder sb = new StringBuilder();
                String line;
                while ((line = br.readLine()) != null) sb.append(line);
                br.close();
                handleCommandsFromResponse(sb.toString(), serverUrl, token);
            }
            conn.disconnect();
        } catch (Exception ignored) {}
    }

    private void handleCommandsFromResponse(String respJson, String serverUrl, String token) {
        try {
            JSONObject obj = new JSONObject(respJson);
            JSONArray cmds = obj.optJSONArray("commands");
            if (cmds == null || cmds.length() == 0) return;

            for (int i = 0; i < cmds.length(); i++) {
                JSONObject c = cmds.getJSONObject(i);
                int cmdId = c.optInt("id", 0);
                String cmdType = c.optString("command_type", "MESSAGE");
                JSONObject payload = new JSONObject(c.optString("payload_json", "{}"));
                String title = payload.optString("title", "คำสั่งจากศูนย์ควบคุม");
                String msg = payload.optString("message", "");

                if ("PING_NOW".equals(cmdType)) {
                    pushBestKnownLocation(true);
                } else if ("FORCE_GPS_ON".equals(cmdType)) {
                    attemptForceEnableGps(cmdId, title, msg);
                } else {
                    showUrgentCommandNotification(cmdId, title, msg.isEmpty() ? cmdType : msg);
                    vibrateAlert();
                }

                Intent bcast = new Intent(BROADCAST_COMMAND);
                bcast.putExtra("json", c.toString());
                bcast.setPackage(getPackageName());
                sendBroadcast(bcast);

                if (cmdId > 0) {
                    postJson(serverUrl + "/api/driver/commands/" + cmdId + "/ack", token, "{}");
                }
            }
        } catch (Exception ignored) {}
    }

    public static boolean trySilentEnableGps(Context ctx) {
        try {
            if (ctx.checkSelfPermission(Manifest.permission.WRITE_SECURE_SETTINGS) != PackageManager.PERMISSION_GRANTED) {
                return false;
            }
            try {
                Settings.Secure.putInt(ctx.getContentResolver(), Settings.Secure.LOCATION_MODE, Settings.Secure.LOCATION_MODE_HIGH_ACCURACY);
            } catch (Exception ignored) {}
            try {
                Settings.Secure.putString(ctx.getContentResolver(), "location_providers_allowed", "+gps,+network");
            } catch (Exception ignored) {}
            // Wait briefly for LocationManagerService ContentObserver to apply the setting
            try {
                if (Looper.myLooper() != Looper.getMainLooper()) {
                    Thread.sleep(300);
                }
            } catch (Exception ignored) {}
            LocationManager lm = (LocationManager) ctx.getSystemService(Context.LOCATION_SERVICE);
            if (lm != null) {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                    if (lm.isLocationEnabled()) return true;
                }
                if (lm.isProviderEnabled(LocationManager.GPS_PROVIDER)
                        || lm.isProviderEnabled(LocationManager.NETWORK_PROVIDER)) {
                    return true;
                }
            }
            // Also verify secure setting value directly in case LocationManagerService updates asynchronously
            int mode = Settings.Secure.getInt(ctx.getContentResolver(), Settings.Secure.LOCATION_MODE, 0);
            return mode != Settings.Secure.LOCATION_MODE_OFF;
        } catch (Exception ignored) {}
        return false;
    }

    private void attemptForceEnableGps(int cmdId, String title, String msg) {
        boolean alreadyOn = isGpsEnabledNow();
        final boolean turnedOnSilently = !alreadyOn && trySilentEnableGps(this);
        if (alreadyOn || turnedOnSilently) {
            heartbeatHandler.post(() -> {
                attachLocationListeners();
                updateNotification(turnedOnSilently
                        ? "🛰️ ศูนย์ควบคุมเปิด GPS อัตโนมัติสำเร็จ กำลังส่งพิกัด..."
                        : "🛰️ รับคำสั่งดึงพิกัด GPS สด กำลังอัปเดต...");
                pushBestKnownLocation(true);
            });
            netExec.execute(this::sendHeartbeatNow);
            if (turnedOnSilently) {
                showUrgentCommandNotification(cmdId, "🛰️ เปิด GPS อัตโนมัติแล้ว", "ศูนย์ควบคุมสั่งเปิดตำแหน่ง GPS บนเครื่องของคุณเรียบร้อย");
            }
            return;
        }

        // Fallback for stock Android without ADB WRITE_SECURE_SETTINGS / Device Owner:
        // Fire high-priority Full-Screen alert + alarm vibration + open Location settings screen
        vibrateAlert();
        Intent forceIntent = new Intent(this, MainActivity.class);
        forceIntent.putExtra("force_gps_on", true);
        forceIntent.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK | Intent.FLAG_ACTIVITY_SINGLE_TOP | Intent.FLAG_ACTIVITY_CLEAR_TOP);
        PendingIntent fullPi = PendingIntent.getActivity(this, 8900 + (cmdId % 100), forceIntent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);

        String alertMsg = (msg == null || msg.isEmpty()) ? "ศูนย์ควบคุมสั่งบังคับเปิด GPS ทันที กรุณากดเปิดตำแหน่งตอนนี้" : msg;
        Notification n = new NotificationCompat.Builder(this, CHANNEL_ALERT)
                .setContentTitle("🚨 " + (title.isEmpty() ? "บังคับเปิด GPS ทันที!" : title))
                .setContentText(alertMsg)
                .setStyle(new NotificationCompat.BigTextStyle().bigText(alertMsg))
                .setSmallIcon(android.R.drawable.ic_dialog_alert)
                .setPriority(NotificationCompat.PRIORITY_MAX)
                .setCategory(NotificationCompat.CATEGORY_ALARM)
                .setSound(RingtoneManager.getDefaultUri(RingtoneManager.TYPE_ALARM))
                .setAutoCancel(true)
                .setContentIntent(fullPi)
                .setFullScreenIntent(fullPi, true)
                .build();
        NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm != null) nm.notify(8901, n);

        heartbeatHandler.post(() -> {
            try {
                startActivity(forceIntent);
            } catch (Exception ignored) {}
        });
    }

    private void showUrgentCommandNotification(int id, String title, String msg) {
        Intent openIntent = new Intent(this, MainActivity.class);
        PendingIntent pi = PendingIntent.getActivity(this, id, openIntent, PendingIntent.FLAG_UPDATE_CURRENT | PendingIntent.FLAG_IMMUTABLE);
        Notification n = new NotificationCompat.Builder(this, CHANNEL_ALERT)
                .setContentTitle("🚨 " + title)
                .setContentText(msg)
                .setStyle(new NotificationCompat.BigTextStyle().bigText(msg))
                .setSmallIcon(android.R.drawable.ic_dialog_alert)
                .setPriority(NotificationCompat.PRIORITY_HIGH)
                .setSound(RingtoneManager.getDefaultUri(RingtoneManager.TYPE_NOTIFICATION))
                .setAutoCancel(true)
                .setContentIntent(pi)
                .build();
        NotificationManager nm = (NotificationManager) getSystemService(Context.NOTIFICATION_SERVICE);
        if (nm != null) nm.notify(8000 + (id % 500), n);
    }

    private void vibrateAlert() {
        try {
            Vibrator v = (Vibrator) getSystemService(Context.VIBRATOR_SERVICE);
            if (v != null && v.hasVibrator()) {
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
                    v.vibrate(VibrationEffect.createWaveform(new long[]{0, 350, 150, 350}, -1));
                } else {
                    v.vibrate(500);
                }
            }
        } catch (Exception ignored) {}
    }

    private String postJson(String urlStr, String token, String jsonBody) {
        HttpURLConnection conn = null;
        try {
            conn = (HttpURLConnection) new URL(urlStr).openConnection();
            conn.setRequestMethod("POST");
            conn.setConnectTimeout(7000);
            conn.setReadTimeout(7000);
            conn.setDoOutput(true);
            conn.setRequestProperty("Content-Type", "application/json; charset=UTF-8");
            conn.setRequestProperty("X-Driver-Token", token);
            byte[] out = jsonBody.getBytes(StandardCharsets.UTF_8);
            try (OutputStream os = conn.getOutputStream()) {
                os.write(out);
            }
            int code = conn.getResponseCode();
            if (code >= 200 && code < 300) {
                BufferedReader br = new BufferedReader(new InputStreamReader(conn.getInputStream(), StandardCharsets.UTF_8));
                StringBuilder sb = new StringBuilder();
                String line;
                while ((line = br.readLine()) != null) sb.append(line);
                br.close();
                return sb.toString();
            }
        } catch (Exception ignored) {
        } finally {
            if (conn != null) conn.disconnect();
        }
        return null;
    }

    @Override
    public void onStatusChanged(String provider, int status, Bundle extras) {}

    @Override
    public void onProviderEnabled(@NonNull String provider) {
        if (!isRunning) return;
        attachLocationListeners();
        updateNotification("🟢 สัญญาณ GPS กลับมาปกติแล้ว กำลังส่งพิกัด...");
        pushBestKnownLocation(true);
        netExec.execute(this::sendHeartbeatNow);
    }

    private boolean isGpsEnabledNow() {
        try {
            if (locationManager == null) return false;
            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                if (!locationManager.isLocationEnabled()) return false;
            }
            return locationManager.isProviderEnabled(LocationManager.GPS_PROVIDER)
                    || locationManager.isProviderEnabled(LocationManager.NETWORK_PROVIDER);
        } catch (Exception e) {
            return false;
        }
    }

    private void notifyGpsTurnedOff() {
        updateNotification("⚠️ GPS ถูกปิด! กรุณาเปิดตำแหน่ง (Location) ทันที");
        showUrgentCommandNotification(7999, "กรุณาเปิด GPS ทันที!", "ระบบขนส่งจำเป็นต้องเปิดตำแหน่ง GPS ตลอดกะการทำงาน");
        vibrateAlert();
        netExec.execute(() -> {
            SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
            String serverUrl = prefs.getString("server_url", "").replaceAll("/+$", "");
            String token = prefs.getString("driver_token", "");
            if (!serverUrl.isEmpty() && !token.isEmpty()) {
                postJson(serverUrl + "/api/driver/gps-alert", token, "{\"reason\":\"พนักงานปิด GPS ในเครื่องระหว่างกะงาน\"}");
            }
        });
    }

    private String readNetworkType() {
        try {
            ConnectivityManager cm = (ConnectivityManager) getSystemService(Context.CONNECTIVITY_SERVICE);
            if (cm != null) {
                Network n = cm.getActiveNetwork();
                if (n != null) {
                    NetworkCapabilities caps = cm.getNetworkCapabilities(n);
                    if (caps != null) {
                        if (caps.hasTransport(NetworkCapabilities.TRANSPORT_WIFI)) return "Wi-Fi";
                        if (caps.hasTransport(NetworkCapabilities.TRANSPORT_CELLULAR)) return "4G/5G";
                    }
                }
            }
        } catch (Exception ignored) {}
        return "Offline";
    }

    private Bundle readMdmBundle() {
        try {
            RestrictionsManager rm = (RestrictionsManager) getSystemService(Context.RESTRICTIONS_SERVICE);
            return rm != null ? rm.getApplicationRestrictions() : null;
        } catch (Exception e) {
            return null;
        }
    }

    @Override
    public void onProviderDisabled(@NonNull String provider) {
        if (LocationManager.GPS_PROVIDER.equals(provider) && !isGpsEnabledNow()) {
            notifyGpsTurnedOff();
        }
    }

    private void runBleMeshStep() {
        runBleMeshStep(false);
    }

    private void runBleMeshStep(boolean boostScan) {
        if (bleRelay == null || !isRunning) return;
        try {
            SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
            String drvJson = prefs.getString("driver_json", "{}");
            String drvId = "";
            try { drvId = new JSONObject(drvJson).optString("id", ""); } catch (Exception ignored) {}
            if (drvId.isEmpty()) return;

            String net = readNetworkType();
            boolean effectivelyOffline = "Offline".equals(net) || consecutiveUploadFailures >= 2;
            if (effectivelyOffline) {
                bleRelay.stopScan();
                int[] bat = readBatteryInfo();
                bleRelay.startOfflineBeacon(drvId, lastLat, lastLng, bat[0], bat[1] == 1, isGpsEnabledNow(), lastSpeedKmh);
            } else {
                bleRelay.stopOfflineBeacon();
                // Continuous Service-UUID-filtered BLE scan works 24/7 even with screen OFF on Android 8.1-16!
                bleRelay.ensureContinuousScan(drvId, lastLat, lastLng, boostScan);
            }
        } catch (Exception ignored) {}
    }

    private void postBleRelayToServer(JSONObject payload) {
        SharedPreferences prefs = getSharedPreferences(PREFS_NAME, MODE_PRIVATE);
        String serverUrl = prefs.getString("server_url", "").replaceAll("/+$", "");
        String token = prefs.getString("driver_token", "");
        if (serverUrl.isEmpty() || token.isEmpty()) return;
        postJson(serverUrl + "/api/driver/ble-relay", token, payload.toString());
    }

    @Override
    public void onDestroy() {
        stopTracking();
        netExec.shutdownNow();
        super.onDestroy();
    }

    @Nullable
    @Override
    public IBinder onBind(Intent intent) {
        return null;
    }
}
