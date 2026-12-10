'use client';

import { useState, useEffect } from 'react';
import { motion, AnimatePresence } from 'framer-motion';
import { AlertsService, type AlertListResponse } from '@/src/api/generated';
import { Card, CardHeader, CardTitle, CardContent } from '@/shared/ui/Card';
import { Badge } from '@/shared/ui/Badge';
import { Skeleton } from '@/shared/ui/Skeleton';

interface LiveAlertsProps {
  onZoneClick?: (zoneId: string) => void;
}

const API_ROOT = (process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8000').replace(/\/api\/?$/, '');
const SENSOR_ONLINE_WINDOW_MS = 20000;

interface LiveTelemetryStatus {
  status: string;
  water_height_cm: number;
  risk_level: string;
  timestamp: string | null;
}

export function LiveAlerts({ onZoneClick }: LiveAlertsProps = {}) {
  const [alerts, setAlerts] = useState<AlertListResponse[]>([]);
  const [telemetry, setTelemetry] = useState<LiveTelemetryStatus | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());
  const [loading, setLoading] = useState(true);

  const fetchAlertsAndSensor = async () => {
    try {
      const [alertsRes, telemetryRes] = await Promise.allSettled([
        AlertsService.getAlertsApiAlertsGet(),
        fetch(`${API_ROOT}/telemetry/latest`, { cache: 'no-store' }).then((r) =>
          r.ok ? r.json() : null
        ),
      ]);
      if (alertsRes.status === 'fulfilled' && Array.isArray(alertsRes.value)) {
        setAlerts(alertsRes.value.slice(0, 10));
      }
      if (telemetryRes.status === 'fulfilled' && telemetryRes.value) {
        setTelemetry(telemetryRes.value);
      }
      setNowMs(Date.now());
    } catch (err) {
      console.error(err);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    void fetchAlertsAndSensor();
    const id = setInterval(() => {
      void fetchAlertsAndSensor();
    }, 4000);
    return () => clearInterval(id);
  }, []);

  const isSensorOnline =
    Boolean(telemetry?.timestamp) &&
    nowMs - new Date(telemetry!.timestamp!).getTime() <= SENSOR_ONLINE_WINDOW_MS;

  return (
    <Card className="h-full flex flex-col bg-gradient-to-b from-white/70 to-red-50/30 border-red-100/50">
      <CardHeader className="pb-3">
        <CardTitle className="flex justify-between items-center gap-2">
          <span className="flex items-center gap-2">
            <span className="relative flex h-3 w-3">
              <span className="animate-ping absolute inline-flex h-full w-full rounded-full bg-red-400 opacity-75"></span>
              <span className="relative inline-flex rounded-full h-3 w-3 bg-red-500"></span>
            </span>
            Live Alerts
          </span>
          <span
            className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-0.5 text-[11px] font-semibold border ${
              isSensorOnline
                ? 'bg-emerald-50 text-emerald-700 border-emerald-200'
                : 'bg-slate-100 text-slate-600 border-slate-200'
            }`}
          >
            <span
              className={`h-2 w-2 rounded-full ${
                isSensorOnline ? 'bg-emerald-500 animate-pulse' : 'bg-slate-400'
              }`}
            />
            {isSensorOnline ? 'Sensor Online (Active)' : 'Sensor Offline (Inactive)'}
          </span>
        </CardTitle>
        <p className="text-[11px] text-slate-500 mt-1">
          {isSensorOnline && telemetry
            ? `ESP32 Live: ${telemetry.water_height_cm.toFixed(1)} cm • ${new Date(telemetry.timestamp!).toLocaleTimeString()}`
            : telemetry?.timestamp
              ? `Last ESP32 reading: ${new Date(telemetry.timestamp).toLocaleTimeString()}`
              : 'Waiting for ESP32 telemetry'}
        </p>
      </CardHeader>
      <CardContent className="flex-1 overflow-y-auto overflow-x-hidden pr-2">
        {loading ? (
          <div className="space-y-4">
            {[1, 2, 3].map(i => <Skeleton key={i} className="h-20 w-full rounded-xl" />)}
          </div>
        ) : alerts.length === 0 ? (
          <div className="flex flex-col items-center justify-center h-40 text-slate-400">
            <p>No active alerts</p>
          </div>
        ) : (
          <div className="space-y-3">
            <AnimatePresence>
              {alerts.map((alert, i) => (
                <motion.div
                  key={alert.id}
                  onClick={() => onZoneClick?.(alert.zone_id)}
                  initial={{ opacity: 0, scale: 0.95 }}
                  animate={{ opacity: 1, scale: 1 }}
                  transition={{ delay: i * 0.1 }}
                  className="p-4 rounded-xl border border-red-100 bg-white/60 hover:bg-white/90 transition-colors shadow-sm cursor-pointer"
                >
                  <div className="flex justify-between items-start mb-2">
                    <span className="text-xs font-semibold text-red-500 tracking-wider uppercase truncate pr-2">{alert.headline}</span>
                    <Badge tier={alert.severity as any} />
                  </div>
                  <p className="text-sm font-medium text-slate-800 line-clamp-2">{alert.description}</p>
                  <p className="text-xs text-slate-400 mt-2">{new Date(alert.sent_at).toLocaleString()}</p>
                </motion.div>
              ))}
            </AnimatePresence>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
