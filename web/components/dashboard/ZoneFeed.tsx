'use client';

import { useState, useEffect, useMemo } from 'react';
import { motion, AnimatePresence } from 'framer-motion';
import { ZonesService, type ZoneListResponse } from '@/src/api/generated';
import { Card, CardHeader, CardTitle, CardContent } from '@/shared/ui/Card';
import { Badge } from '@/shared/ui/Badge';
import { Skeleton } from '@/shared/ui/Skeleton';

interface ZoneFeedProps {
  onZoneClick?: (zoneId: string) => void;
}

export function ZoneFeed({ onZoneClick }: ZoneFeedProps = {}) {
  const [zones, setZones] = useState<ZoneListResponse[]>([]);
  const [loading, setLoading] = useState(true);

  useEffect(() => {
    const fetchZones = () => {
      ZonesService.getZonesApiZonesGet()
        .then(setZones)
        .catch(console.error)
        .finally(() => setLoading(false));
    };
    fetchZones();
    const id = setInterval(fetchZones, 10000);
    return () => clearInterval(id);
  }, []);

  const sortedZones = useMemo(() => {
    const riskScore: Record<string, number> = { HIGH: 3, MEDIUM: 2, LOW: 1 };
    return [...zones].sort((a, b) => {
      const tierA = (a.latest_assessment?.tier?.toUpperCase() as keyof typeof riskScore) ?? 'LOW';
      const tierB = (b.latest_assessment?.tier?.toUpperCase() as keyof typeof riskScore) ?? 'LOW';
      const scoreA = riskScore[tierA] ?? 1;
      const scoreB = riskScore[tierB] ?? 1;
      return scoreB - scoreA;
    });
  }, [zones]);

  return (
    <Card className="h-full flex flex-col">
      <CardHeader>
        <CardTitle className="flex justify-between items-center">
          <span>Monitored Zones</span>
          <span className="text-sm font-normal text-slate-500">{zones.length} active</span>
        </CardTitle>
      </CardHeader>
      <CardContent className="flex-1 overflow-y-auto overflow-x-hidden pr-2">
        {loading ? (
          <div className="space-y-4">
            {[1, 2, 3].map(i => <Skeleton key={i} className="h-24 w-full rounded-xl" />)}
          </div>
        ) : (
          <div className="space-y-3">
            <AnimatePresence>
              {sortedZones.map((zone, i) => (
                <motion.div
                  key={zone.id}
                  onClick={() => onZoneClick?.(zone.id)}
                  initial={{ opacity: 0, x: -20 }}
                  animate={{ opacity: 1, x: 0 }}
                  exit={{ opacity: 0, x: 20 }}
                  transition={{ delay: i * 0.05 }}
                  className="p-4 rounded-xl border border-white/40 bg-white/40 hover:bg-white/60 transition-colors flex flex-col justify-center cursor-pointer"
                >
                  <div className="flex justify-between items-start mb-1 gap-2">
                    <div>
                      <h4 className="font-semibold text-slate-800 leading-tight pt-0.5">{zone.name}</h4>
                      <div className="flex flex-wrap items-center gap-1.5 mt-0.5">
                        {(zone as any).current_water_level?.metres != null && (
                          <span className="text-xs font-medium text-blue-600">
                            Level: {((zone as any).current_water_level.metres * 100).toFixed(1)} cm ({(zone as any).current_water_level.metres.toFixed(2)} m)
                          </span>
                        )}
                        {zone.latest_assessment?.explanation?.includes('ESP32') && (
                          <span className="text-[10px] font-semibold px-1.5 py-0.5 rounded bg-red-50 text-red-700 border border-red-200">
                            ESP32
                          </span>
                        )}
                        {zone.latest_assessment?.explanation?.includes('Escalated due to') && (
                          <span className="text-[10px] font-semibold px-1.5 py-0.5 rounded bg-amber-50 text-amber-700 border border-amber-200">
                            Upstream Escalation
                          </span>
                        )}
                      </div>
                    </div>
                    <div className="shrink-0">
                      <Badge tier={(zone.latest_assessment?.tier as any) || 'LOW'} />
                    </div>
                  </div>
                  <p className="text-sm text-slate-500 line-clamp-2 leading-relaxed">
                    {zone.latest_assessment?.explanation || 'No recent data'}
                  </p>
                </motion.div>
              ))}
            </AnimatePresence>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
