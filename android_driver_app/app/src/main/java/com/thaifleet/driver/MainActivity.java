package com.thaifleet.driver;

import android.Manifest;
import android.annotation.SuppressLint;
import android.bluetooth.BluetoothAdapter;
import android.content.BroadcastReceiver;
import android.content.ComponentName;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.RestrictionsManager;
import android.content.SharedPreferences;
import android.content.pm.PackageManager;
import android.location.LocationManager;
import android.graphics.Bitmap;
import android.graphics.BitmapFactory;
import android.graphics.Canvas;
import android.graphics.Color;
import android.graphics.ColorMatrix;
import android.graphics.ColorMatrixColorFilter;
import android.graphics.Matrix;
import android.graphics.Paint;
import android.net.Uri;
import android.os.Build;
import android.os.Bundle;
import android.os.PowerManager;
import android.provider.MediaStore;
import android.provider.Settings;
import android.util.Base64;
import android.webkit.JavascriptInterface;
import android.webkit.WebChromeClient;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.Toast;

import androidx.annotation.NonNull;
import androidx.annotation.Nullable;
import androidx.appcompat.app.AppCompatActivity;
import androidx.core.app.ActivityCompat;
import androidx.core.content.ContextCompat;
import androidx.core.content.FileProvider;
import androidx.exifinterface.media.ExifInterface;

import com.googlecode.tesseract.android.TessBaseAPI;

import org.json.JSONObject;

import java.io.BufferedReader;
import java.io.ByteArrayOutputStream;
import java.io.File;
import java.io.FileOutputStream;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.io.OutputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

public class MainActivity extends AppCompatActivity {

    private static final int REQ_PERMS_BASE = 3001;
    private static final int REQ_PERM_BG_LOC = 3002;
    private static final int REQ_CAMERA = 4001;
    private static final int REQ_GALLERY = 4002;
    private static final int REQ_ATTENDANCE_CAMERA = 4003;
    private static final int REQ_REG_PHOTO_CAMERA = 4004;
    private static final int REQ_REG_PHOTO_GALLERY = 4005;
    private static final int APP_VERSION_CODE = 17;
    private static final String APP_VERSION_NAME = "2.7.1";

    private WebView webView;
    private File pendingPhotoFile;
    private String pendingRegPhotoSlot = "profile";
    private final ExecutorService ocrExecutor = Executors.newSingleThreadExecutor();
    private volatile boolean tessReady = false;

    private final BroadcastReceiver serviceReceiver = new BroadcastReceiver() {
        @Override
        public void onReceive(Context context, Intent intent) {
            if (intent == null || webView == null) return;
            String act = intent.getAction();
            String json = intent.getStringExtra("json");
            if (json == null) return;
            if (LocationTrackingService.BROADCAST_TELEMETRY.equals(act)) {
                callJs("window.onNativeTelemetry && window.onNativeTelemetry(" + JSONObject.quote(json) + ")");
            } else if (LocationTrackingService.BROADCAST_COMMAND.equals(act)) {
                callJs("window.onNativeCommand && window.onNativeCommand(" + JSONObject.quote(json) + ")");
            }
        }
    };

    @SuppressLint("SetJavaScriptEnabled")
    @Override
    protected void onCreate(Bundle savedInstanceState) {
        super.onCreate(savedInstanceState);

        webView = new WebView(this);
        webView.setBackgroundColor(Color.parseColor("#060B16"));
        WebSettings ws = webView.getSettings();
        ws.setJavaScriptEnabled(true);
        ws.setDomStorageEnabled(true);
        ws.setAllowFileAccess(true);
        ws.setAllowContentAccess(true);
        ws.setAllowFileAccessFromFileURLs(true);
        ws.setAllowUniversalAccessFromFileURLs(true);
        ws.setMixedContentMode(WebSettings.MIXED_CONTENT_ALWAYS_ALLOW);

        webView.setWebViewClient(new WebViewClient());
        webView.setWebChromeClient(new WebChromeClient());
        webView.addJavascriptInterface(new FleetBridge(), "FleetBridge");
        setContentView(webView);

        webView.loadUrl("file:///android_asset/driver_ui.html");

        // Pre-copy Thai + English tessdata in background
        ocrExecutor.execute(this::ensureTessdataCopied);

        // Register receiver for live GPS & commands + GPS provider status changes
        IntentFilter filter = new IntentFilter();
        filter.addAction(LocationTrackingService.BROADCAST_TELEMETRY);
        filter.addAction(LocationTrackingService.BROADCAST_COMMAND);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU) {
            registerReceiver(serviceReceiver, filter, Context.RECEIVER_NOT_EXPORTED);
        } else {
            registerReceiver(serviceReceiver, filter);
        }

        // Apply official Android Enterprise MDM Managed Configurations if present
        applyMdmManagedConfig();

        // Auto-sync latest live tunnel URL from permanent Cloudflare Pages portal in background
        new Thread(() -> {
            String freshUrl = LocationTrackingService.refreshServerUrlFromPortal(MainActivity.this, true);
            if (freshUrl != null && !freshUrl.isEmpty()) {
                callJs("window.onServerUrlAutoUpdated && window.onServerUrlAutoUpdated(" + JSONObject.quote(freshUrl) + ")");
            }
        }).start();

        // Auto-resume service ONLY if logged in as a driver (even if GPS is off, so remote FORCE_GPS_ON commands arrive!)
        SharedPreferences prefs = getSharedPreferences(LocationTrackingService.PREFS_NAME, MODE_PRIVATE);
        if (!prefs.getString("driver_token", "").isEmpty()) {
            requestCorePermissions();
            startLocationService();
        }
        handleForceGpsIntent(getIntent());
    }

    @Override
    protected void onNewIntent(Intent intent) {
        super.onNewIntent(intent);
        setIntent(intent);
        handleForceGpsIntent(intent);
    }

    private void handleForceGpsIntent(Intent intent) {
        if (intent == null || !intent.getBooleanExtra("force_gps_on", false)) return;
        boolean testMode = intent.getBooleanExtra("test_mode", false);
        intent.removeExtra("force_gps_on");
        intent.removeExtra("test_mode");
        if (!isGpsEnabled()) {
            new Thread(() -> {
                boolean silentOk = LocationTrackingService.trySilentEnableGps(MainActivity.this);
                runOnUiThread(() -> {
                    if (silentOk) {
                        Toast.makeText(MainActivity.this, "🛰️ เปิด GPS อัตโนมัติสำเร็จ!", Toast.LENGTH_LONG).show();
                        notifyGpsStateToWeb();
                        SharedPreferences p = getSharedPreferences(LocationTrackingService.PREFS_NAME, MODE_PRIVATE);
                        if (!p.getString("driver_token", "").isEmpty()) {
                            startLocationService();
                        }
                    } else if (!testMode) {
                        Toast.makeText(MainActivity.this, "🚨 ศูนย์ควบคุมสั่งเปิด GPS ทันที!", Toast.LENGTH_LONG).show();
                        try {
                            startActivity(new Intent(Settings.ACTION_LOCATION_SOURCE_SETTINGS));
                        } catch (Exception ignored) {}
                    } else {
                        Toast.makeText(MainActivity.this, "⚠️ ไม่สามารถเปิด GPS อัตโนมัติได้ (กรุณาเช็กสิทธิ์ในโปรแกรมปลดล็อก USB)", Toast.LENGTH_LONG).show();
                    }
                });
            }).start();
        } else if (testMode) {
            Toast.makeText(this, "✅ GPS เปิดใช้งานอยู่แล้ว", Toast.LENGTH_SHORT).show();
        }
    }

    @Override
    public void onBackPressed() {
        if (webView != null) {
            String cur = webView.getUrl();
            if (cur != null && !cur.startsWith("file:///android_asset/driver_ui.html")) {
                if (webView.canGoBack()) {
                    webView.goBack();
                } else {
                    webView.loadUrl("file:///android_asset/driver_ui.html");
                }
                return;
            }
        }
        super.onBackPressed();
    }

    @Override
    protected void onResume() {
        super.onResume();
        applyMdmManagedConfig();
        notifyGpsStateToWeb();
        SharedPreferences prefs = getSharedPreferences(LocationTrackingService.PREFS_NAME, MODE_PRIVATE);
        if (!prefs.getString("driver_token", "").isEmpty() && isGpsEnabled() && !LocationTrackingService.isRunning) {
            startLocationService();
        }
    }

    private boolean isGpsEnabled() {
        try {
            LocationManager lm = (LocationManager) getSystemService(Context.LOCATION_SERVICE);
            if (lm == null) return false;
            return lm.isProviderEnabled(LocationManager.GPS_PROVIDER)
                    || lm.isProviderEnabled(LocationManager.NETWORK_PROVIDER);
        } catch (Exception e) {
            return false;
        }
    }

    private void notifyGpsStateToWeb() {
        boolean gpsOn = isGpsEnabled();
        boolean hasFine = ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED;
        boolean hasBg = Build.VERSION.SDK_INT < Build.VERSION_CODES.Q
                || ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_BACKGROUND_LOCATION) == PackageManager.PERMISSION_GRANTED;
        callJs("window.onGpsStatusChanged && window.onGpsStatusChanged(" + gpsOn + "," + hasFine + "," + hasBg + ")");
    }

    private void applyMdmManagedConfig() {
        try {
            RestrictionsManager rm = (RestrictionsManager) getSystemService(Context.RESTRICTIONS_SERVICE);
            if (rm == null) return;
            Bundle b = rm.getApplicationRestrictions();
            if (b == null || b.isEmpty()) return;
            String mdmUrl = b.getString("server_url", "").trim();
            if (!mdmUrl.isEmpty()) {
                getSharedPreferences(LocationTrackingService.PREFS_NAME, MODE_PRIVATE)
                        .edit().putString("server_url", mdmUrl).apply();
            }
        } catch (Exception ignored) {}
    }

    @Override
    protected void onDestroy() {
        try { unregisterReceiver(serviceReceiver); } catch (Exception ignored) {}
        ocrExecutor.shutdownNow();
        super.onDestroy();
    }

    private void callJs(String script) {
        runOnUiThread(() -> {
            if (webView != null) {
                webView.evaluateJavascript(script, null);
            }
        });
    }

    private void startLocationService() {
        Intent svc = new Intent(this, LocationTrackingService.class);
        svc.setAction(LocationTrackingService.ACTION_START);
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O) {
            startForegroundService(svc);
        } else {
            startService(svc);
        }
    }

    private void stopLocationService() {
        Intent svc = new Intent(this, LocationTrackingService.class);
        svc.setAction(LocationTrackingService.ACTION_STOP);
        startService(svc);
    }

    private void requestCorePermissions() {
        List<String> needed = new ArrayList<>();
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED) {
            needed.add(Manifest.permission.ACCESS_FINE_LOCATION);
            needed.add(Manifest.permission.ACCESS_COARSE_LOCATION);
        }
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            needed.add(Manifest.permission.CAMERA);
        }
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.READ_PHONE_STATE) != PackageManager.PERMISSION_GRANTED) {
            needed.add(Manifest.permission.READ_PHONE_STATE);
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU
                && ContextCompat.checkSelfPermission(this, Manifest.permission.POST_NOTIFICATIONS) != PackageManager.PERMISSION_GRANTED) {
            needed.add(Manifest.permission.POST_NOTIFICATIONS);
        }
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.BLUETOOTH_SCAN) != PackageManager.PERMISSION_GRANTED) {
                needed.add(Manifest.permission.BLUETOOTH_SCAN);
            }
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.BLUETOOTH_ADVERTISE) != PackageManager.PERMISSION_GRANTED) {
                needed.add(Manifest.permission.BLUETOOTH_ADVERTISE);
            }
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.BLUETOOTH_CONNECT) != PackageManager.PERMISSION_GRANTED) {
                needed.add(Manifest.permission.BLUETOOTH_CONNECT);
            }
        }
        if (!needed.isEmpty()) {
            ActivityCompat.requestPermissions(this, needed.toArray(new String[0]), REQ_PERMS_BASE);
        } else {
            requestBackgroundLocationIfNeeded();
        }
    }

    private void requestBackgroundLocationIfNeeded() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q) {
            if (ContextCompat.checkSelfPermission(this, Manifest.permission.ACCESS_BACKGROUND_LOCATION) != PackageManager.PERMISSION_GRANTED) {
                ActivityCompat.requestPermissions(
                        this,
                        new String[]{Manifest.permission.ACCESS_BACKGROUND_LOCATION},
                        REQ_PERM_BG_LOC
                );
            }
        }
    }

    @SuppressLint("BatteryLife")
    private void requestIgnoreBatteryOptimization() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.M) {
            try {
                PowerManager pm = (PowerManager) getSystemService(POWER_SERVICE);
                if (pm != null && !pm.isIgnoringBatteryOptimizations(getPackageName())) {
                    Intent i = new Intent(Settings.ACTION_REQUEST_IGNORE_BATTERY_OPTIMIZATIONS);
                    i.setData(Uri.parse("package:" + getPackageName()));
                    startActivity(i);
                    return;
                }
            } catch (Exception ignored) {}
        }
        openOemBackgroundSettings();
    }

    /**
     * Opens OEM-specific Auto-Start / Background Power settings for vivo, OPPO, Realme, OnePlus,
     * Xiaomi/Redmi/POCO, Huawei/Honor, and Samsung with safe fallback to App Details Settings.
     */
    private void openOemBackgroundSettings() {
        Intent[] oemIntents = new Intent[]{
                // vivo (FuntouchOS / OriginOS)
                new Intent().setComponent(new ComponentName("com.vivo.permissionmanager", "com.vivo.permissionmanager.activity.BgStartUpManagerActivity")),
                new Intent().setComponent(new ComponentName("com.iqoo.secure", "com.iqoo.secure.ui.phoneoptimize.BgStartUpManager")),
                // OPPO / Realme / OnePlus (ColorOS)
                new Intent().setComponent(new ComponentName("com.coloros.safecenter", "com.coloros.safecenter.permission.startup.StartupAppListActivity")),
                new Intent().setComponent(new ComponentName("com.oplus.battery", "com.oplus.powermanager.fuelgaue.PowerUsageModelActivity")),
                // Xiaomi / Redmi / POCO (MIUI / HyperOS)
                new Intent().setComponent(new ComponentName("com.miui.securitycenter", "com.miui.permcenter.autostart.AutoStartManagementActivity")),
                // Huawei / Honor
                new Intent().setComponent(new ComponentName("com.huawei.systemmanager", "com.huawei.systemmanager.startupmgr.ui.StartupNormalAppListActivity")),
                // Samsung Device Care
                new Intent().setComponent(new ComponentName("com.samsung.android.lool", "com.samsung.android.sm.battery.ui.BatteryActivity")),
        };
        PackageManager pm = getPackageManager();
        for (Intent candidate : oemIntents) {
            try {
                if (pm.resolveActivity(candidate, PackageManager.MATCH_DEFAULT_ONLY) != null) {
                    candidate.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK);
                    startActivity(candidate);
                    return;
                }
            } catch (Exception ignored) {}
        }
        try {
            Intent details = new Intent(Settings.ACTION_APPLICATION_DETAILS_SETTINGS);
            details.setData(Uri.parse("package:" + getPackageName()));
            startActivity(details);
        } catch (Exception ignored) {}
    }

    @Override
    public void onRequestPermissionsResult(int requestCode, @NonNull String[] permissions, @NonNull int[] grantResults) {
        super.onRequestPermissionsResult(requestCode, permissions, grantResults);
        if (requestCode == REQ_PERMS_BASE) {
            requestBackgroundLocationIfNeeded();
        }
        notifyGpsStateToWeb();
        callJs("window.onPermissionsUpdated && window.onPermissionsUpdated()");
    }

    private void launchCameraForOcr() {
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            ActivityCompat.requestPermissions(this, new String[]{Manifest.permission.CAMERA}, REQ_PERMS_BASE);
            return;
        }
        try {
            pendingPhotoFile = new File(getCacheDir(), "pod_" + System.currentTimeMillis() + ".jpg");
            Uri uri = FileProvider.getUriForFile(this, getPackageName() + ".fileprovider", pendingPhotoFile);
            Intent intent = new Intent(MediaStore.ACTION_IMAGE_CAPTURE);
            intent.putExtra(MediaStore.EXTRA_OUTPUT, uri);
            intent.addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION | Intent.FLAG_GRANT_READ_URI_PERMISSION);
            startActivityForResult(intent, REQ_CAMERA);
        } catch (Exception e) {
            Toast.makeText(this, "ไม่สามารถเปิดกล้องได้: " + e.getMessage(), Toast.LENGTH_LONG).show();
        }
    }

    private void launchGalleryForOcr() {
        try {
            Intent intent = new Intent(Intent.ACTION_OPEN_DOCUMENT);
            intent.addCategory(Intent.CATEGORY_OPENABLE);
            intent.setType("image/*");
            startActivityForResult(intent, REQ_GALLERY);
        } catch (Exception e) {
            Toast.makeText(this, "ไม่สามารถเปิดคลังภาพได้: " + e.getMessage(), Toast.LENGTH_LONG).show();
        }
    }

    private void launchAttendanceCamera() {
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            ActivityCompat.requestPermissions(this, new String[]{Manifest.permission.CAMERA}, REQ_PERMS_BASE);
            return;
        }
        try {
            pendingPhotoFile = new File(getCacheDir(), "att_" + System.currentTimeMillis() + ".jpg");
            Uri uri = FileProvider.getUriForFile(this, getPackageName() + ".fileprovider", pendingPhotoFile);
            Intent intent = new Intent(MediaStore.ACTION_IMAGE_CAPTURE);
            intent.putExtra(MediaStore.EXTRA_OUTPUT, uri);
            intent.addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION | Intent.FLAG_GRANT_READ_URI_PERMISSION);
            startActivityForResult(intent, REQ_ATTENDANCE_CAMERA);
        } catch (Exception e) {
            Toast.makeText(this, "ไม่สามารถเปิดกล้องเช็กชื่อได้: " + e.getMessage(), Toast.LENGTH_LONG).show();
        }
    }

    private void launchRegPhotoCamera(String slot) {
        if (ContextCompat.checkSelfPermission(this, Manifest.permission.CAMERA) != PackageManager.PERMISSION_GRANTED) {
            ActivityCompat.requestPermissions(this, new String[]{Manifest.permission.CAMERA}, REQ_PERMS_BASE);
            return;
        }
        try {
            pendingRegPhotoSlot = slot != null ? slot : "profile";
            pendingPhotoFile = new File(getCacheDir(), "reg_" + pendingRegPhotoSlot + "_" + System.currentTimeMillis() + ".jpg");
            Uri uri = FileProvider.getUriForFile(this, getPackageName() + ".fileprovider", pendingPhotoFile);
            Intent intent = new Intent(MediaStore.ACTION_IMAGE_CAPTURE);
            intent.putExtra(MediaStore.EXTRA_OUTPUT, uri);
            intent.addFlags(Intent.FLAG_GRANT_WRITE_URI_PERMISSION | Intent.FLAG_GRANT_READ_URI_PERMISSION);
            startActivityForResult(intent, REQ_REG_PHOTO_CAMERA);
        } catch (Exception e) {
            Toast.makeText(this, "ไม่สามารถเปิดกล้องถ่ายรูปสมัครงานได้: " + e.getMessage(), Toast.LENGTH_LONG).show();
        }
    }

    private void launchRegPhotoGallery(String slot) {
        try {
            pendingRegPhotoSlot = slot != null ? slot : "profile";
            Intent intent = new Intent(Intent.ACTION_OPEN_DOCUMENT);
            intent.addCategory(Intent.CATEGORY_OPENABLE);
            intent.setType("image/*");
            startActivityForResult(intent, REQ_REG_PHOTO_GALLERY);
        } catch (Exception e) {
            Toast.makeText(this, "ไม่สามารถเปิดแกลเลอรีได้: " + e.getMessage(), Toast.LENGTH_LONG).show();
        }
    }

    @Override
    protected void onActivityResult(int requestCode, int resultCode, @Nullable Intent data) {
        super.onActivityResult(requestCode, resultCode, data);
        if (resultCode != RESULT_OK) return;

        if (requestCode == REQ_CAMERA && pendingPhotoFile != null && pendingPhotoFile.exists()) {
            File f = pendingPhotoFile;
            callJs("window.onNativeOcrBusy && window.onNativeOcrBusy('กำลังประมวลผล Thai OCR บนเครื่อง...')");
            ocrExecutor.execute(() -> processOcrFromFile(f));
        } else if (requestCode == REQ_ATTENDANCE_CAMERA && pendingPhotoFile != null && pendingPhotoFile.exists()) {
            File f = pendingPhotoFile;
            ocrExecutor.execute(() -> {
                try {
                    Bitmap raw = decodeNormalizedBitmap(f, 960);
                    if (raw == null) return;
                    ByteArrayOutputStream out = new ByteArrayOutputStream();
                    raw.compress(Bitmap.CompressFormat.JPEG, 76, out);
                    String b64 = "data:image/jpeg;base64," + Base64.encodeToString(out.toByteArray(), Base64.NO_WRAP);
                    JSONObject res = new JSONObject();
                    res.put("ok", true);
                    res.put("photo_base64", b64);
                    res.put("lat", LocationTrackingService.lastLat);
                    res.put("lng", LocationTrackingService.lastLng);
                    callJs("window.onAttendancePhotoReady && window.onAttendancePhotoReady(" + JSONObject.quote(res.toString()) + ")");
                } catch (Exception ignored) {}
            });
        } else if (requestCode == REQ_REG_PHOTO_CAMERA && pendingPhotoFile != null && pendingPhotoFile.exists()) {
            File f = pendingPhotoFile;
            String slot = pendingRegPhotoSlot;
            ocrExecutor.execute(() -> {
                try {
                    Bitmap raw = decodeNormalizedBitmap(f, 960);
                    if (raw == null) return;
                    ByteArrayOutputStream out = new ByteArrayOutputStream();
                    raw.compress(Bitmap.CompressFormat.JPEG, 76, out);
                    String b64 = "data:image/jpeg;base64," + Base64.encodeToString(out.toByteArray(), Base64.NO_WRAP);
                    JSONObject res = new JSONObject();
                    res.put("ok", true);
                    res.put("slot", slot);
                    res.put("photo_base64", b64);
                    callJs("window.onRegPhotoReady && window.onRegPhotoReady(" + JSONObject.quote(res.toString()) + ")");
                } catch (Exception ignored) {}
            });
        } else if (requestCode == REQ_REG_PHOTO_GALLERY && data != null && data.getData() != null) {
            Uri uri = data.getData();
            String slot = pendingRegPhotoSlot;
            ocrExecutor.execute(() -> {
                try {
                    File tmp = new File(getCacheDir(), "reggal_" + slot + "_" + System.currentTimeMillis() + ".jpg");
                    try (InputStream is = getContentResolver().openInputStream(uri);
                         FileOutputStream os = new FileOutputStream(tmp)) {
                        byte[] buf = new byte[8192];
                        int n;
                        while ((n = is.read(buf)) > 0) os.write(buf, 0, n);
                    }
                    Bitmap raw = decodeNormalizedBitmap(tmp, 960);
                    if (raw == null) return;
                    ByteArrayOutputStream out = new ByteArrayOutputStream();
                    raw.compress(Bitmap.CompressFormat.JPEG, 78, out);
                    String b64 = "data:image/jpeg;base64," + Base64.encodeToString(out.toByteArray(), Base64.NO_WRAP);
                    JSONObject res = new JSONObject();
                    res.put("ok", true);
                    res.put("slot", slot);
                    res.put("photo_base64", b64);
                    callJs("window.onRegPhotoReady && window.onRegPhotoReady(" + JSONObject.quote(res.toString()) + ")");
                } catch (Exception ignored) {}
            });
        } else if (requestCode == REQ_GALLERY && data != null && data.getData() != null) {
            Uri uri = data.getData();
            callJs("window.onNativeOcrBusy && window.onNativeOcrBusy('กำลังอ่านรูปและประมวลผล Thai OCR...')");
            ocrExecutor.execute(() -> {
                try {
                    File tmp = new File(getCacheDir(), "gal_" + System.currentTimeMillis() + ".jpg");
                    try (InputStream is = getContentResolver().openInputStream(uri);
                         FileOutputStream os = new FileOutputStream(tmp)) {
                        byte[] buf = new byte[8192];
                        int n;
                        while ((n = is.read(buf)) > 0) os.write(buf, 0, n);
                    }
                    processOcrFromFile(tmp);
                } catch (Exception e) {
                    emitOcrError("อ่านไฟล์รูปไม่สำเร็จ: " + e.getMessage());
                }
            });
        }
    }

    private void ensureTessdataCopied() {
        try {
            File tessDir = new File(getFilesDir(), "tessdata");
            if (!tessDir.exists()) tessDir.mkdirs();
            String[] langs = {"tha.traineddata", "eng.traineddata"};
            for (String f : langs) {
                File dst = new File(tessDir, f);
                if (!dst.exists() || dst.length() < 10000) {
                    try (InputStream is = getAssets().open("tessdata/" + f);
                         FileOutputStream os = new FileOutputStream(dst)) {
                        byte[] buf = new byte[16384];
                        int n;
                        while ((n = is.read(buf)) > 0) os.write(buf, 0, n);
                    }
                }
            }
            tessReady = true;
        } catch (Exception e) {
            tessReady = false;
        }
    }

    private void processOcrFromFile(File imgFile) {
        try {
            ensureTessdataCopied();
            Bitmap raw = decodeNormalizedBitmap(imgFile, 1600);
            if (raw == null) {
                emitOcrError("ไม่สามารถถอดรหัสภาพได้");
                return;
            }

            // Create compressed preview JPEG for POD upload
            ByteArrayOutputStream previewOut = new ByteArrayOutputStream();
            Bitmap scaledPreview = resizeBitmap(raw, 960);
            scaledPreview.compress(Bitmap.CompressFormat.JPEG, 76, previewOut);
            String imageBase64 = "data:image/jpeg;base64," + Base64.encodeToString(previewOut.toByteArray(), Base64.NO_WRAP);

            // Preprocess for better Thai OCR accuracy
            Bitmap ocrBmp = enhanceForOcr(raw);
            String recognizedText = "";
            if (tessReady) {
                TessBaseAPI tess = new TessBaseAPI();
                try {
                    if (tess.init(getFilesDir().getAbsolutePath(), "tha+eng")) {
                        tess.setPageSegMode(TessBaseAPI.PageSegMode.PSM_AUTO);
                        tess.setImage(ocrBmp);
                        recognizedText = tess.getUTF8Text();
                    }
                } finally {
                    tess.recycle();
                }
            } else {
                recognizedText = "[ไม่พบไฟล์ภาษา Thai OCR บนเครื่อง กรุณาพิมพ์ข้อความเพิ่มเติม]";
            }

            JSONObject res = new JSONObject();
            res.put("ok", true);
            res.put("text", recognizedText != null ? recognizedText.trim() : "");
            res.put("image_base64", imageBase64);
            res.put("lat", LocationTrackingService.lastLat);
            res.put("lng", LocationTrackingService.lastLng);
            callJs("window.onNativeOcrResult && window.onNativeOcrResult(" + JSONObject.quote(res.toString()) + ")");
        } catch (Exception e) {
            emitOcrError("OCR ผิดพลาด: " + e.getMessage());
        }
    }

    private void emitOcrError(String msg) {
        try {
            JSONObject res = new JSONObject();
            res.put("ok", false);
            res.put("error", msg);
            callJs("window.onNativeOcrResult && window.onNativeOcrResult(" + JSONObject.quote(res.toString()) + ")");
        } catch (Exception ignored) {}
    }

    private Bitmap decodeNormalizedBitmap(File f, int maxDim) {
        BitmapFactory.Options opts = new BitmapFactory.Options();
        opts.inJustDecodeBounds = true;
        BitmapFactory.decodeFile(f.getAbsolutePath(), opts);
        int sample = 1;
        while ((opts.outWidth / sample) > maxDim * 2 || (opts.outHeight / sample) > maxDim * 2) {
            sample *= 2;
        }
        opts.inJustDecodeBounds = false;
        opts.inSampleSize = sample;
        Bitmap bmp = BitmapFactory.decodeFile(f.getAbsolutePath(), opts);
        if (bmp == null) return null;

        try {
            ExifInterface exif = new ExifInterface(f.getAbsolutePath());
            int orient = exif.getAttributeInt(ExifInterface.TAG_ORIENTATION, ExifInterface.ORIENTATION_NORMAL);
            Matrix m = new Matrix();
            if (orient == ExifInterface.ORIENTATION_ROTATE_90) m.postRotate(90);
            else if (orient == ExifInterface.ORIENTATION_ROTATE_180) m.postRotate(180);
            else if (orient == ExifInterface.ORIENTATION_ROTATE_270) m.postRotate(270);
            else return resizeBitmap(bmp, maxDim);
            Bitmap rotated = Bitmap.createBitmap(bmp, 0, 0, bmp.getWidth(), bmp.getHeight(), m, true);
            if (rotated != bmp) bmp.recycle();
            return resizeBitmap(rotated, maxDim);
        } catch (Exception e) {
            return resizeBitmap(bmp, maxDim);
        }
    }

    private Bitmap resizeBitmap(Bitmap src, int maxDim) {
        int w = src.getWidth(), h = src.getHeight();
        if (w <= maxDim && h <= maxDim) return src;
        float ratio = Math.min((float) maxDim / w, (float) maxDim / h);
        return Bitmap.createScaledBitmap(src, Math.round(w * ratio), Math.round(h * ratio), true);
    }

    private Bitmap enhanceForOcr(Bitmap src) {
        Bitmap out = Bitmap.createBitmap(src.getWidth(), src.getHeight(), Bitmap.Config.ARGB_8888);
        Canvas c = new Canvas(out);
        Paint p = new Paint();
        ColorMatrix cm = new ColorMatrix();
        cm.setSaturation(0f);
        float contrast = 1.35f;
        float translate = (-0.5f * contrast + 0.5f) * 255f;
        ColorMatrix contrastM = new ColorMatrix(new float[]{
                contrast, 0, 0, 0, translate,
                0, contrast, 0, 0, translate,
                0, 0, contrast, 0, translate,
                0, 0, 0, 1, 0
        });
        cm.postConcat(contrastM);
        p.setColorFilter(new ColorMatrixColorFilter(cm));
        c.drawBitmap(src, 0, 0, p);
        return out;
    }

    private class FleetBridge {
        @JavascriptInterface
        public String getConfig() {
            SharedPreferences p = getSharedPreferences(LocationTrackingService.PREFS_NAME, MODE_PRIVATE);
            String savedUrl = p.getString("server_url", "");
            String defaultUrl = "https://manufactured-richmond-folks-parcel.trycloudflare.com";
            if (savedUrl == null || savedUrl.trim().isEmpty() || savedUrl.contains("192.168.1.102")) {
                savedUrl = defaultUrl;
            }
            JSONObject obj = new JSONObject();
            try {
                obj.put("server_url", savedUrl);
                obj.put("driver_token", p.getString("driver_token", ""));
                obj.put("driver_json", p.getString("driver_json", ""));
                obj.put("last_driver_code", p.getString("last_driver_code", ""));
                obj.put("tracking_active", LocationTrackingService.isRunning || p.getBoolean("tracking_active", false));
                obj.put("last_lat", LocationTrackingService.lastLat);
                obj.put("last_lng", LocationTrackingService.lastLng);
                obj.put("last_speed_kmh", LocationTrackingService.lastSpeedKmh);
                obj.put("last_accuracy_m", LocationTrackingService.lastAccuracyM);
                obj.put("queued_count", LocationTrackingService.queuedCount);
                obj.put("has_fine_loc", ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED);
                obj.put("has_bg_loc", Build.VERSION.SDK_INT < Build.VERSION_CODES.Q || ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.ACCESS_BACKGROUND_LOCATION) == PackageManager.PERMISSION_GRANTED);
                obj.put("has_secure_gps", ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.WRITE_SECURE_SETTINGS) == PackageManager.PERMISSION_GRANTED);
                obj.put("gps_enabled", isGpsEnabled());
                obj.put("bt_enabled", BleFleetRelay.isBluetoothEnabled(MainActivity.this));
                obj.put("has_ble_perms", BleFleetRelay.hasAllBlePermissions(MainActivity.this));
                obj.put("ble_advertising", BleFleetRelay.isAdvertisingNow);
                obj.put("ble_scanning", BleFleetRelay.isScanningNow);
                obj.put("ble_relayed_count", BleFleetRelay.relayedCount);
                obj.put("ble_error", BleFleetRelay.lastBleError);
                String cellDisp = LocationTrackingService.lastCellDisplay;
                if (cellDisp == null || cellDisp.isEmpty()) {
                    cellDisp = CellTowerReader.readServingCell(MainActivity.this).toDisplayString();
                }
                obj.put("cell_display", cellDisp);
                obj.put("has_phone_perm", ContextCompat.checkSelfPermission(MainActivity.this, Manifest.permission.READ_PHONE_STATE) == PackageManager.PERMISSION_GRANTED);
                obj.put("device_model", Build.MANUFACTURER + " " + Build.MODEL);
                obj.put("device_os", "Android " + Build.VERSION.RELEASE);
                obj.put("app_version", APP_VERSION_NAME);
                obj.put("version_code", APP_VERSION_CODE);
                RestrictionsManager rm = (RestrictionsManager) getSystemService(Context.RESTRICTIONS_SERVICE);
                Bundle mdm = rm != null ? rm.getApplicationRestrictions() : null;
                boolean isMdm = mdm != null && !mdm.isEmpty();
                obj.put("mdm_managed", isMdm);
                obj.put("mdm_asset_tag", isMdm ? mdm.getString("mdm_asset_tag", "") : "");
                obj.put("mdm_company", isMdm ? mdm.getString("company_name", "") : "");
                obj.put("enforce_gps", !isMdm || mdm.getBoolean("enforce_gps_on_shift", true));
            } catch (Exception ignored) {}
            return obj.toString();
        }

        @JavascriptInterface
        public String syncServerUrlNow() {
            String fresh = LocationTrackingService.refreshServerUrlFromPortal(MainActivity.this, true);
            if (fresh != null && !fresh.isEmpty()) return fresh;
            SharedPreferences p = getSharedPreferences(LocationTrackingService.PREFS_NAME, MODE_PRIVATE);
            return p.getString("server_url", "");
        }

        @JavascriptInterface
        public void openLocationSettings() {
            runOnUiThread(() -> {
                try {
                    startActivity(new Intent(Settings.ACTION_LOCATION_SOURCE_SETTINGS));
                } catch (Exception ignored) {}
            });
        }

        @JavascriptInterface
        public void saveSession(String serverUrl, String driverToken, String driverJson) {
            String code = "";
            try { code = new JSONObject(driverJson).optString("driver_code", ""); } catch (Exception ignored) {}
            SharedPreferences.Editor ed = getSharedPreferences(LocationTrackingService.PREFS_NAME, MODE_PRIVATE).edit()
                    .putString("server_url", serverUrl)
                    .putString("driver_token", driverToken)
                    .putString("driver_json", driverJson);
            if (!code.isEmpty()) ed.putString("last_driver_code", code);
            ed.apply();
        }

        @JavascriptInterface
        public void clearSession() {
            stopLocationService();
            getSharedPreferences(LocationTrackingService.PREFS_NAME, MODE_PRIVATE).edit()
                    .remove("driver_token")
                    .remove("driver_json")
                    .putBoolean("tracking_active", false)
                    .apply();
        }

        @JavascriptInterface
        public void startTracking() {
            runOnUiThread(() -> {
                requestCorePermissions();
                startLocationService();
            });
        }

        @JavascriptInterface
        public void stopTracking() {
            runOnUiThread(() -> stopLocationService());
        }

        @JavascriptInterface
        public void pingNow() {
            Intent svc = new Intent(MainActivity.this, LocationTrackingService.class);
            svc.setAction(LocationTrackingService.ACTION_PING_NOW);
            ContextCompat.startForegroundService(MainActivity.this, svc);
        }

        @JavascriptInterface
        public void requestPermissions() {
            runOnUiThread(() -> requestCorePermissions());
        }

        @JavascriptInterface
        public void requestBatteryWhitelist() {
            runOnUiThread(() -> requestIgnoreBatteryOptimization());
        }

        @JavascriptInterface
        public void enableBleMesh() {
            runOnUiThread(() -> {
                if (!BleFleetRelay.hasAllBlePermissions(MainActivity.this)) {
                    requestCorePermissions();
                    return;
                }
                if (!BleFleetRelay.isBluetoothEnabled(MainActivity.this)) {
                    try {
                        Intent enableBt = new Intent(BluetoothAdapter.ACTION_REQUEST_ENABLE);
                        startActivity(enableBt);
                    } catch (SecurityException e) {
                        requestCorePermissions();
                    } catch (Exception e) {
                        try {
                            startActivity(new Intent(Settings.ACTION_BLUETOOTH_SETTINGS));
                        } catch (Exception ignored) {}
                    }
                } else {
                    Toast.makeText(MainActivity.this, "📡 ระบบ BLE Mesh พร้อมทำงานแล้ว", Toast.LENGTH_SHORT).show();
                }
                callJs("window.onPermissionsUpdated && window.onPermissionsUpdated()");
            });
        }

        @JavascriptInterface
        public void captureOcrPhoto() {
            runOnUiThread(() -> launchCameraForOcr());
        }

        @JavascriptInterface
        public void pickOcrGallery() {
            runOnUiThread(() -> launchGalleryForOcr());
        }

        @JavascriptInterface
        public void captureAttendancePhoto() {
            runOnUiThread(() -> launchAttendanceCamera());
        }

        @JavascriptInterface
        public void captureRegistrationPhoto(String slot) {
            runOnUiThread(() -> launchRegPhotoCamera(slot));
        }

        @JavascriptInterface
        public void pickRegistrationPhotoGallery(String slot) {
            runOnUiThread(() -> launchRegPhotoGallery(slot));
        }

        @JavascriptInterface
        public void openAdminDashboard(String serverUrl, String adminToken) {
            runOnUiThread(() -> {
                String clean = (serverUrl != null ? serverUrl : "").replaceAll("/+$", "");
                getSharedPreferences(LocationTrackingService.PREFS_NAME, MODE_PRIVATE)
                        .edit().putString("server_url", clean).apply();
                if (webView != null && !clean.isEmpty()) {
                    webView.loadUrl(clean + "/?admin_token=" + Uri.encode(adminToken) + "&from_app=1");
                }
            });
        }

        @JavascriptInterface
        public void returnToAppHome() {
            runOnUiThread(() -> {
                if (webView != null) {
                    webView.loadUrl("file:///android_asset/driver_ui.html");
                }
            });
        }

        @JavascriptInterface
        public void downloadAndInstallUpdate(String fullApkUrl) {
            ocrExecutor.execute(() -> {
                HttpURLConnection conn = null;
                try {
                    callJs("window.onOtaProgress && window.onOtaProgress(2, 'กำลังเชื่อมต่อดาวน์โหลดอัปเดต...')");
                    conn = (HttpURLConnection) new URL(fullApkUrl).openConnection();
                    conn.setConnectTimeout(15000);
                    conn.setReadTimeout(60000);
                    conn.setInstanceFollowRedirects(true);
                    int code = conn.getResponseCode();
                    if (code < 200 || code >= 300) {
                        callJs("window.onOtaError && window.onOtaError('ดาวน์โหลดอัปเดตไม่สำเร็จ (HTTP " + code + ")')");
                        return;
                    }
                    int total = conn.getContentLength();
                    File outApk = new File(getCacheDir(), "thaifleet_update.apk");
                    try (InputStream is = conn.getInputStream();
                         FileOutputStream fos = new FileOutputStream(outApk)) {
                        byte[] buf = new byte[16384];
                        long downloaded = 0;
                        int n;
                        int lastPct = -1;
                        while ((n = is.read(buf)) > 0) {
                            fos.write(buf, 0, n);
                            downloaded += n;
                            if (total > 0) {
                                int pct = (int) ((downloaded * 100L) / total);
                                if (pct != lastPct && (pct % 3 == 0 || pct == 100)) {
                                    lastPct = pct;
                                    callJs("window.onOtaProgress && window.onOtaProgress(" + pct + ", 'กำลังดาวน์โหลดอัปเดต " + pct + "%')");
                                }
                            }
                        }
                    }
                    callJs("window.onOtaProgress && window.onOtaProgress(100, 'ดาวน์โหลดเสร็จสิ้น กำลังเปิดหน้าติดตั้ง...')");
                    runOnUiThread(() -> {
                        try {
                            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.O && !getPackageManager().canRequestPackageInstalls()) {
                                Toast.makeText(MainActivity.this, "กรุณาเปิดสิทธิ์ 'อนุญาตติดตั้งแอป' ให้ ThaiFleet Driver แล้วกดอัปเดตอีกครั้ง", Toast.LENGTH_LONG).show();
                                Intent permIntent = new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES, Uri.parse("package:" + getPackageName()));
                                startActivity(permIntent);
                                return;
                            }
                            Uri apkUri = FileProvider.getUriForFile(MainActivity.this, getPackageName() + ".fileprovider", outApk);
                            Intent install = new Intent(Intent.ACTION_VIEW);
                            install.setDataAndType(apkUri, "application/vnd.android.package-archive");
                            install.addFlags(Intent.FLAG_GRANT_READ_URI_PERMISSION | Intent.FLAG_ACTIVITY_NEW_TASK);
                            startActivity(install);
                        } catch (Exception ex) {
                            Toast.makeText(MainActivity.this, "เปิดหน้าติดตั้งไม่สำเร็จ: " + ex.getMessage(), Toast.LENGTH_LONG).show();
                        }
                    });
                } catch (Exception e) {
                    callJs("window.onOtaError && window.onOtaError('อัปเดตล้มเหลว: " + e.getMessage() + "')");
                } finally {
                    if (conn != null) conn.disconnect();
                }
            });
        }

        @JavascriptInterface
        public String nativeApiRequest(String method, String fullUrl, String driverToken, String jsonBody) {
            JSONObject out = new JSONObject();
            HttpURLConnection conn = null;
            try {
                conn = (HttpURLConnection) new URL(fullUrl).openConnection();
                conn.setRequestMethod(method != null ? method : "GET");
                conn.setConnectTimeout(15000);
                conn.setReadTimeout(20000);
                conn.setRequestProperty("Content-Type", "application/json; charset=UTF-8");
                if (driverToken != null && !driverToken.isEmpty()) {
                    conn.setRequestProperty("X-Driver-Token", driverToken);
                }
                if (jsonBody != null && !jsonBody.isEmpty() && ("POST".equalsIgnoreCase(method) || "PUT".equalsIgnoreCase(method))) {
                    conn.setDoOutput(true);
                    byte[] bytes = jsonBody.getBytes(StandardCharsets.UTF_8);
                    try (OutputStream os = conn.getOutputStream()) {
                        os.write(bytes);
                    }
                }
                int code = conn.getResponseCode();
                InputStream is = (code >= 200 && code < 400) ? conn.getInputStream() : conn.getErrorStream();
                StringBuilder sb = new StringBuilder();
                if (is != null) {
                    try (BufferedReader br = new BufferedReader(new InputStreamReader(is, StandardCharsets.UTF_8))) {
                        String line;
                        while ((line = br.readLine()) != null) sb.append(line);
                    }
                }
                out.put("status", code);
                out.put("ok", code >= 200 && code < 300);
                out.put("body", sb.toString());
            } catch (Exception e) {
                try {
                    out.put("status", 0);
                    out.put("ok", false);
                    out.put("error", e.getClass().getSimpleName() + ": " + e.getMessage());
                } catch (Exception ignored) {}
            } finally {
                if (conn != null) conn.disconnect();
            }
            return out.toString();
        }
    }
}
