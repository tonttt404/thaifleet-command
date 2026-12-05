package com.thaifleet.driver;

import android.Manifest;
import android.content.Context;
import android.content.pm.PackageManager;
import android.os.Build;
import android.telephony.CellIdentityGsm;
import android.telephony.CellIdentityLte;
import android.telephony.CellIdentityNr;
import android.telephony.CellIdentityWcdma;
import android.telephony.CellInfo;
import android.telephony.CellInfoGsm;
import android.telephony.CellInfoLte;
import android.telephony.CellInfoNr;
import android.telephony.CellInfoWcdma;
import android.telephony.CellSignalStrength;
import android.telephony.TelephonyManager;

import androidx.core.content.ContextCompat;

import java.util.List;

/**
 * Reads the current serving cellular tower (5G NR / 4G LTE / 3G WCDMA / 2G GSM)
 * using official Android TelephonyManager APIs (requires ACCESS_FINE_LOCATION + optional READ_PHONE_STATE).
 */
public class CellTowerReader {

    public static class CellTowerInfo {
        public String radio = "";
        public int mcc = 0;
        public int mnc = 0;
        public int lac = 0;
        public long cid = 0;
        public int dbm = 0;
        public String operator = "";

        public boolean isValid() {
            return mcc > 0 && lac > 0 && cid > 0;
        }

        public String toDisplayString() {
            if (!isValid()) {
                return operator.isEmpty() ? "ไม่พบข้อมูลเสาสัญญาณ" : operator;
            }
            return String.format("%s %s · MCC:%d MNC:%02d LAC:%d CID:%d (%d dBm)",
                    radio.isEmpty() ? "CELL" : radio,
                    operator.isEmpty() ? "TH" : operator,
                    mcc, mnc, lac, cid, dbm);
        }
    }

    private static int parseIntSafe(String s) {
        if (s == null || s.isEmpty()) return 0;
        try {
            return Integer.parseInt(s.trim());
        } catch (Exception e) {
            return 0;
        }
    }

    public static CellTowerInfo readServingCell(Context ctx) {
        CellTowerInfo out = new CellTowerInfo();
        try {
            if (ContextCompat.checkSelfPermission(ctx, Manifest.permission.ACCESS_FINE_LOCATION) != PackageManager.PERMISSION_GRANTED) {
                return out;
            }
            TelephonyManager tm = (TelephonyManager) ctx.getSystemService(Context.TELEPHONY_SERVICE);
            if (tm == null) return out;

            try {
                String opName = tm.getNetworkOperatorName();
                if (opName != null) out.operator = opName.trim();
            } catch (Exception ignored) {}

            // Fallback MCC/MNC from network operator string (e.g., "52004")
            try {
                String plmn = tm.getNetworkOperator();
                if (plmn != null && plmn.length() >= 5) {
                    out.mcc = parseIntSafe(plmn.substring(0, 3));
                    out.mnc = parseIntSafe(plmn.substring(3));
                }
            } catch (Exception ignored) {}

            List<CellInfo> cells = tm.getAllCellInfo();
            if (cells == null || cells.isEmpty()) return out;

            // Prefer registered serving cell first
            CellInfo chosen = null;
            for (CellInfo ci : cells) {
                if (ci != null && ci.isRegistered()) {
                    chosen = ci;
                    break;
                }
            }
            if (chosen == null) chosen = cells.get(0);
            if (chosen == null) return out;

            if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.Q && chosen instanceof CellInfoNr) {
                CellInfoNr nr = (CellInfoNr) chosen;
                CellIdentityNr id = (CellIdentityNr) nr.getCellIdentity();
                out.radio = "5G";
                int mcc = parseIntSafe(id.getMccString());
                int mnc = parseIntSafe(id.getMncString());
                if (mcc > 0) out.mcc = mcc;
                if (mnc >= 0 && id.getMncString() != null) out.mnc = mnc;
                int tac = id.getTac();
                long nci = id.getNci();
                if (tac > 0 && tac != Integer.MAX_VALUE) out.lac = tac;
                if (nci > 0 && nci != Long.MAX_VALUE) out.cid = nci;
                CellSignalStrength ss = nr.getCellSignalStrength();
                if (ss != null) out.dbm = ss.getDbm();
            } else if (chosen instanceof CellInfoLte) {
                CellInfoLte lte = (CellInfoLte) chosen;
                CellIdentityLte id = lte.getCellIdentity();
                out.radio = "4G";
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                    int mcc = parseIntSafe(id.getMccString());
                    int mnc = parseIntSafe(id.getMncString());
                    if (mcc > 0) out.mcc = mcc;
                    if (id.getMncString() != null) out.mnc = mnc;
                } else {
                    if (id.getMcc() > 0 && id.getMcc() != Integer.MAX_VALUE) out.mcc = id.getMcc();
                    if (id.getMnc() >= 0 && id.getMnc() != Integer.MAX_VALUE) out.mnc = id.getMnc();
                }
                int tac = id.getTac();
                int ci = id.getCi();
                if (tac > 0 && tac != Integer.MAX_VALUE) out.lac = tac;
                if (ci > 0 && ci != Integer.MAX_VALUE) out.cid = ci;
                out.dbm = lte.getCellSignalStrength().getDbm();
            } else if (chosen instanceof CellInfoWcdma) {
                CellInfoWcdma w = (CellInfoWcdma) chosen;
                CellIdentityWcdma id = w.getCellIdentity();
                out.radio = "3G";
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                    int mcc = parseIntSafe(id.getMccString());
                    int mnc = parseIntSafe(id.getMncString());
                    if (mcc > 0) out.mcc = mcc;
                    if (id.getMncString() != null) out.mnc = mnc;
                } else {
                    if (id.getMcc() > 0 && id.getMcc() != Integer.MAX_VALUE) out.mcc = id.getMcc();
                    if (id.getMnc() >= 0 && id.getMnc() != Integer.MAX_VALUE) out.mnc = id.getMnc();
                }
                int lac = id.getLac();
                int cid = id.getCid();
                if (lac > 0 && lac != Integer.MAX_VALUE) out.lac = lac;
                if (cid > 0 && cid != Integer.MAX_VALUE) out.cid = cid;
                out.dbm = w.getCellSignalStrength().getDbm();
            } else if (chosen instanceof CellInfoGsm) {
                CellInfoGsm g = (CellInfoGsm) chosen;
                CellIdentityGsm id = g.getCellIdentity();
                out.radio = "2G";
                if (Build.VERSION.SDK_INT >= Build.VERSION_CODES.P) {
                    int mcc = parseIntSafe(id.getMccString());
                    int mnc = parseIntSafe(id.getMncString());
                    if (mcc > 0) out.mcc = mcc;
                    if (id.getMncString() != null) out.mnc = mnc;
                } else {
                    if (id.getMcc() > 0 && id.getMcc() != Integer.MAX_VALUE) out.mcc = id.getMcc();
                    if (id.getMnc() >= 0 && id.getMnc() != Integer.MAX_VALUE) out.mnc = id.getMnc();
                }
                int lac = id.getLac();
                int cid = id.getCid();
                if (lac > 0 && lac != Integer.MAX_VALUE) out.lac = lac;
                if (cid > 0 && cid != Integer.MAX_VALUE) out.cid = cid;
                out.dbm = g.getCellSignalStrength().getDbm();
            }
        } catch (SecurityException ignored) {
        } catch (Exception ignored) {}
        return out;
    }
}
