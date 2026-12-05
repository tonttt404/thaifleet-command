package com.thaifleet.driver;

import android.Manifest;
import android.bluetooth.BluetoothAdapter;
import android.bluetooth.BluetoothManager;
import android.bluetooth.le.AdvertiseCallback;
import android.bluetooth.le.AdvertiseData;
import android.bluetooth.le.AdvertiseSettings;
import android.bluetooth.le.BluetoothLeAdvertiser;
import android.bluetooth.le.BluetoothLeScanner;
import android.bluetooth.le.ScanCallback;
import android.bluetooth.le.ScanFilter;
import android.bluetooth.le.ScanRecord;
import android.bluetooth.le.ScanResult;
import android.bluetooth.le.ScanSettings;
import android.content.Context;
import android.content.pm.PackageManager;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import android.os.ParcelUuid;

import androidx.core.content.ContextCompat;

import org.json.JSONObject;

import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.zip.CRC32;

/**
 * Android 7-16 Production Fleet BLE Mesh Relay (AirTag / SmartTag principle):
 * - Uses 16-bit Service UUID (0xA7F1) + Service Data (17 bytes, total legacy BLE packet 28/31 bytes).
 * - Service UUID ScanFilter is ALLOWED by Android 8.1-16 to run CONTINUOUSLY even when screen is OFF!
 * - Removed `neverForLocation` in Manifest so Android 12-16 never redacts BLE beacons.
 * - Offline devices advertise in BALANCED mode + HIGH TX power immediately when network drops.
 * - Online devices run continuous LOW_POWER hardware-offloaded Service UUID scan (plus 5s LOW_LATENCY boost).
 */
public class BleFleetRelay {
    public static final ParcelUuid SERVICE_UUID = ParcelUuid.fromString("0000A7F1-0000-1000-8000-00805F9B34FB");
    private static final int LEGACY_MANUFACTURER_ID = 0xFFFF;
    private static final byte MAGIC_0 = (byte) 0x54; // 'T'
    private static final byte MAGIC_1 = (byte) 0x46; // 'F'
    private static final long RELAY_DEDUP_MS = 18_000L;
    private static final long ADVERTISE_REFRESH_MS = 30_000L;

    public static volatile boolean isAdvertisingNow = false;
    public static volatile boolean isScanningNow = false;
    public static volatile int relayedCount = 0;
    public static volatile String lastRelaySummary = "";
    public static volatile String lastBleError = "";

    public interface RelayPoster {
        void postBleRelay(JSONObject payload);
    }

    private final Context ctx;
    private final Handler handler = new Handler(Looper.getMainLooper());
    private final RelayPoster poster;
    private final Map<Long, Long> lastRelayedMs = new ConcurrentHashMap<>();

    private BluetoothLeAdvertiser advertiser;
    private BluetoothLeScanner scanner;
    private boolean isAdvertising = false;
    private boolean isScanning = false;
    private byte[] lastAdvertisedPayload = null;
    private long lastAdvertiseStartMs = 0L;
    private volatile double selfRelayLat = 0.0;
    private volatile double selfRelayLng = 0.0;
    private volatile long selfDriverHash = 0L;

    private final AdvertiseCallback advertiseCallback = new AdvertiseCallback() {
        @Override
        public void onStartSuccess(AdvertiseSettings settingsInEffect) {
            isAdvertising = true;
            isAdvertisingNow = true;
            lastBleError = "";
        }

        @Override
        public void onStartFailure(int errorCode) {
            isAdvertising = false;
            isAdvertisingNow = false;
            lastBleError = "ADV_ERR_" + errorCode;
        }
    };

    private final ScanCallback scanCallback = new ScanCallback() {
        @Override
        public void onScanResult(int callbackType, ScanResult result) {
            handleScanResult(result);
        }

        @Override
        public void onBatchScanResults(List<ScanResult> results) {
            if (results == null) return;
            for (ScanResult r : results) handleScanResult(r);
        }

        @Override
        public void onScanFailed(int errorCode) {
            isScanning = false;
            isScanningNow = false;
            lastBleError = "SCAN_ERR_" + errorCode;
        }
    };

    public BleFleetRelay(Context context, RelayPoster poster) {
        this.ctx = context.getApplicationContext();
        this.poster = poster;
    }

    public static long crc32Hash(String driverId) {
        if (driverId == null || driverId.isEmpty()) return 0L;
        CRC32 crc = new CRC32();
        crc.update(driverId.getBytes(StandardCharsets.UTF_8));
        return crc.getValue() & 0xFFFFFFFFL;
    }

    public static boolean isBluetoothEnabled(Context context) {
        try {
            BluetoothManager bm = (BluetoothManager) context.getSystemService(Context.BLUETOOTH_SERVICE);
            BluetoothAdapter adapter = bm != null ? bm.getAdapter() : null;
            return adapter != null && adapter.isEnabled();
        } catch (Exception e) {
            return false;
        }
    }

    public static boolean hasAllBlePermissions(Context context) {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            return ContextCompat.checkSelfPermission(context, Manifest.permission.BLUETOOTH_SCAN) == PackageManager.PERMISSION_GRANTED
                    && ContextCompat.checkSelfPermission(context, Manifest.permission.BLUETOOTH_ADVERTISE) == PackageManager.PERMISSION_GRANTED
                    && ContextCompat.checkSelfPermission(context, Manifest.permission.BLUETOOTH_CONNECT) == PackageManager.PERMISSION_GRANTED;
        }
        return ContextCompat.checkSelfPermission(context, Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED;
    }

    private BluetoothAdapter getAdapter() {
        try {
            BluetoothManager bm = (BluetoothManager) ctx.getSystemService(Context.BLUETOOTH_SERVICE);
            return bm != null ? bm.getAdapter() : null;
        } catch (Exception e) {
            return null;
        }
    }

    private boolean hasAdvertisePerm() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            return ContextCompat.checkSelfPermission(ctx, Manifest.permission.BLUETOOTH_ADVERTISE) == PackageManager.PERMISSION_GRANTED;
        }
        return true;
    }

    private boolean hasScanPerm() {
        if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.S) {
            return ContextCompat.checkSelfPermission(ctx, Manifest.permission.BLUETOOTH_SCAN) == PackageManager.PERMISSION_GRANTED;
        }
        return ContextCompat.checkSelfPermission(ctx, Manifest.permission.ACCESS_FINE_LOCATION) == PackageManager.PERMISSION_GRANTED;
    }

    public synchronized void startOfflineBeacon(
            String driverId,
            double lat,
            double lng,
            int batteryPct,
            boolean isCharging,
            boolean gpsOn,
            float speedKmh
    ) {
        if (driverId == null || driverId.isEmpty()) return;
        BluetoothAdapter adapter = getAdapter();
        if (adapter == null || !adapter.isEnabled() || !hasAdvertisePerm()) {
            isAdvertising = false;
            isAdvertisingNow = false;
            return;
        }

        long hash = crc32Hash(driverId);
        selfDriverHash = hash;
        int latE6 = (int) Math.round(lat * 1_000_000.0);
        int lngE6 = (int) Math.round(lng * 1_000_000.0);
        int batByte = (batteryPct >= 0 && batteryPct <= 100) ? batteryPct : 255;
        int spdByte = Math.max(0, Math.min(255, Math.round(speedKmh)));
        int flags = (gpsOn ? 1 : 0) | (isCharging ? 2 : 0);

        ByteBuffer bb = ByteBuffer.allocate(17).order(ByteOrder.BIG_ENDIAN);
        bb.put(MAGIC_0);
        bb.put(MAGIC_1);
        bb.putInt((int) hash);
        bb.putInt(latE6);
        bb.putInt(lngE6);
        bb.put((byte) (batByte & 0xFF));
        bb.put((byte) (spdByte & 0xFF));
        bb.put((byte) (flags & 0xFF));
        byte[] payloadBytes = bb.array();

        long now = System.currentTimeMillis();
        if (isAdvertising && lastAdvertisedPayload != null
                && Arrays.equals(lastAdvertisedPayload, payloadBytes)
                && (now - lastAdvertiseStartMs) < ADVERTISE_REFRESH_MS) {
            return;
        }

        boolean wasAdv = isAdvertising;
        if (wasAdv) {
            stopOfflineBeacon();
        }
        lastAdvertisedPayload = payloadBytes;
        lastAdvertiseStartMs = now;

        Runnable startTask = () -> startAdvertiseInternal(payloadBytes);
        if (wasAdv) {
            handler.postDelayed(startTask, 250L);
        } else {
            startTask.run();
        }
    }

    private synchronized void startAdvertiseInternal(byte[] payloadBytes) {
        try {
            BluetoothAdapter adapter = getAdapter();
            if (adapter == null || !adapter.isEnabled() || !hasAdvertisePerm()) return;
            advertiser = adapter.getBluetoothLeAdvertiser();
            if (advertiser == null) {
                lastBleError = "NO_ADVERTISER";
                return;
            }

            // BALANCED (~250ms) + HIGH TX power so passing fleet phones catch it within 1-3 seconds!
            AdvertiseSettings settings = new AdvertiseSettings.Builder()
                    .setAdvertiseMode(AdvertiseSettings.ADVERTISE_MODE_BALANCED)
                    .setTxPowerLevel(AdvertiseSettings.ADVERTISE_TX_POWER_HIGH)
                    .setConnectable(false)
                    .setTimeout(0)
                    .build();

            // 16-bit Service UUID (4B) + Service Data (21B) + Flags (3B) = 28B <= 31B legacy BLE limit!
            AdvertiseData data = new AdvertiseData.Builder()
                    .setIncludeDeviceName(false)
                    .setIncludeTxPowerLevel(false)
                    .addServiceUuid(SERVICE_UUID)
                    .addServiceData(SERVICE_UUID, payloadBytes)
                    .build();

            advertiser.startAdvertising(settings, data, advertiseCallback);
        } catch (SecurityException | IllegalStateException e) {
            isAdvertising = false;
            isAdvertisingNow = false;
            lastBleError = "ADV_SEC";
        } catch (Exception e) {
            isAdvertising = false;
            isAdvertisingNow = false;
            lastBleError = "ADV_EX";
        }
    }

    public synchronized void stopOfflineBeacon() {
        lastAdvertisedPayload = null;
        if (!isAdvertising || advertiser == null || !hasAdvertisePerm()) {
            isAdvertising = false;
            isAdvertisingNow = false;
            return;
        }
        try {
            advertiser.stopAdvertising(advertiseCallback);
        } catch (Exception ignored) {}
        isAdvertising = false;
        isAdvertisingNow = false;
    }

    /**
     * Starts continuous hardware-offloaded Service-UUID-filtered BLE scan (works even with screen OFF on Android 8.1-16!).
     */
    public synchronized void ensureContinuousScan(String selfDriverId, double myLat, double myLng, boolean highBoost) {
        selfDriverHash = crc32Hash(selfDriverId);
        selfRelayLat = myLat;
        selfRelayLng = myLng;

        BluetoothAdapter adapter = getAdapter();
        if (adapter == null || !adapter.isEnabled() || !hasScanPerm()) {
            isScanning = false;
            isScanningNow = false;
            return;
        }

        if (isScanning && !highBoost) {
            return; // Already continuously scanning with Service UUID filter!
        }

        if (isScanning) {
            stopScan();
        }

        try {
            scanner = adapter.getBluetoothLeScanner();
            if (scanner == null) {
                lastBleError = "NO_SCANNER";
                return;
            }

            ScanFilter filter = new ScanFilter.Builder()
                    .setServiceUuid(SERVICE_UUID)
                    .build();
            ScanSettings settings = new ScanSettings.Builder()
                    .setScanMode(highBoost ? ScanSettings.SCAN_MODE_LOW_LATENCY : ScanSettings.SCAN_MODE_LOW_POWER)
                    .build();

            isScanning = true;
            isScanningNow = true;
            lastBleError = "";
            scanner.startScan(Collections.singletonList(filter), settings, scanCallback);

            if (highBoost) {
                // Drop back to continuous LOW_POWER scan after 6 seconds of high-speed boost
                handler.postDelayed(() -> ensureContinuousScan(selfDriverId, selfRelayLat, selfRelayLng, false), 6_000L);
            }
        } catch (SecurityException | IllegalStateException e) {
            isScanning = false;
            isScanningNow = false;
            lastBleError = "SCAN_SEC";
        } catch (Exception e) {
            isScanning = false;
            isScanningNow = false;
            lastBleError = "SCAN_EX";
        }
    }

    public synchronized void stopScan() {
        if (!isScanning || scanner == null || !hasScanPerm()) {
            isScanning = false;
            isScanningNow = false;
            return;
        }
        try {
            scanner.stopScan(scanCallback);
        } catch (Exception ignored) {}
        isScanning = false;
        isScanningNow = false;
    }

    private void handleScanResult(ScanResult result) {
        try {
            ScanRecord rec = result.getScanRecord();
            if (rec == null) return;
            byte[] raw = rec.getServiceData(SERVICE_UUID);
            if (raw == null || raw.length < 17) {
                raw = rec.getManufacturerSpecificData(LEGACY_MANUFACTURER_ID);
            }
            if (raw == null || raw.length < 17 || raw[0] != MAGIC_0 || raw[1] != MAGIC_1) return;

            ByteBuffer bb = ByteBuffer.wrap(raw).order(ByteOrder.BIG_ENDIAN);
            bb.get(); // M0 ('T')
            bb.get(); // M1 ('F')
            long targetHash = bb.getInt() & 0xFFFFFFFFL;
            if (targetHash == 0L || targetHash == selfDriverHash) return;

            double lat = bb.getInt() / 1_000_000.0;
            double lng = bb.getInt() / 1_000_000.0;
            int batRaw = bb.get() & 0xFF;
            int spdRaw = bb.get() & 0xFF;
            int flags = bb.get() & 0xFF;

            if (lat < -90.0 || lat > 90.0 || lng < -180.0 || lng > 180.0) return;
            if (Math.abs(lat) < 0.0001 && Math.abs(lng) < 0.0001
                    && Math.abs(selfRelayLat) < 0.0001 && Math.abs(selfRelayLng) < 0.0001) {
                return;
            }

            long now = System.currentTimeMillis();
            Long prev = lastRelayedMs.get(targetHash);
            if (prev != null && (now - prev) < RELAY_DEDUP_MS) return;
            lastRelayedMs.put(targetHash, now);

            JSONObject payload = new JSONObject();
            payload.put("target_hash", targetHash);
            payload.put("lat", lat);
            payload.put("lng", lng);
            payload.put("relay_lat", selfRelayLat);
            payload.put("relay_lng", selfRelayLng);
            payload.put("speed_kmh", (double) spdRaw);
            payload.put("battery_pct", batRaw <= 100 ? batRaw : -1);
            payload.put("is_charging", (flags & 2) != 0 ? 1 : 0);
            payload.put("gps_enabled", (flags & 1) != 0 ? 1 : 0);
            payload.put("rssi", result.getRssi());

            relayedCount++;
            lastRelaySummary = String.format("ช่วยส่งล่าสุด RSSI %d dBm", result.getRssi());
            if (poster != null) poster.postBleRelay(payload);
        } catch (Exception ignored) {}
    }

    public synchronized void shutdown() {
        handler.removeCallbacksAndMessages(null);
        stopOfflineBeacon();
        stopScan();
    }
}
