"use client";

import L from "leaflet";
import "leaflet.markercluster";
import { useEffect, useRef } from "react";
import { MapContainer, TileLayer, useMap } from "react-leaflet";

export interface TruckPos {
  id: string;
  unit_number: string;
  driver: string | null;
  lat: number;
  lng: number;
  heading: number | null;
  speed_mph: number | null;
  located_at: string | null;
  connected: boolean;
}
export type StopBrand = "loves" | "ta";
/* A truck stop on the tracking map (Love's from OpenStreetMap, TA/Petro from TA's list). */
export interface TruckStop {
  brand: StopBrand;
  name: string;
  lat: number;
  lng: number;
  city: string | null;
  state: string | null;
  street?: string | null;
  ref?: string | null;
  zip?: string | null;
  phone?: string | null;
  amenities?: string[];     // per-location list, when the source has one
}

const esc = (s: string) => s.replace(/[&<>"']/g, (c) => `&#${c.charCodeAt(0)};`);

/* A truck marker: a side-view truck with its unit number in the cargo box. */
function truckIcon(t: TruckPos, active: boolean) {
  const cls = active ? "yf-truckm active" : "yf-truckm";
  const label = esc(t.unit_number);
  const fs = label.length > 4 ? 10 : 12;
  return L.divIcon({
    className: "",
    html: `<div class="${cls}">
      <svg viewBox="0 0 56 32" width="56" height="32">
        <circle cx="16" cy="27" r="4" fill="currentColor"/>
        <circle cx="44" cy="27" r="4" fill="currentColor"/>
        <path d="M41 24 V13 H47 L51 18 V24 Z" fill="currentColor"/>
        <rect class="box" x="2" y="5" width="39" height="19" rx="3" stroke-width="2"/>
        <text class="num" x="21.5" y="15" text-anchor="middle" dominant-baseline="central"
              font-size="${fs}" font-weight="700">${label}</text>
      </svg></div>`,
    iconSize: [56, 32], iconAnchor: [28, 27], popupAnchor: [0, -24],
  });
}

const STOP_ICONS: Record<StopBrand, L.DivIcon> = {
  loves: L.divIcon({ className: "", html: `<div class="yf-stop"><img src="/brands/loves.png" alt="" /></div>`,
                     iconSize: [26, 26], iconAnchor: [13, 13], popupAnchor: [0, -13] }),
  ta: L.divIcon({ className: "", html: `<div class="yf-stop"><img src="/brands/ta.png" alt="" /></div>`,
                  iconSize: [26, 26], iconAnchor: [13, 13], popupAnchor: [0, -13] }),
};

function Layers({
  trucks, stops, selectedId, onSelectTruck, onSelectStop, focusStation,
}: {
  trucks: TruckPos[];
  stops: TruckStop[];
  selectedId: string | null;
  onSelectTruck: (id: string) => void;
  onSelectStop?: (s: TruckStop) => void;
  focusStation?: TruckStop | null;
}) {
  const map = useMap();
  const truckLayer = useRef<L.LayerGroup | null>(null);
  const stopLayer = useRef<L.MarkerClusterGroup | null>(null);
  const onSelectStopRef = useRef(onSelectStop);
  onSelectStopRef.current = onSelectStop;

  // Truck-stop cluster (Love's + TA): drawn once, independent of selection. Clicking a stop
  // opens our own detail panel (via onSelectStop) — never Google Maps.
  useEffect(() => {
    const group = L.markerClusterGroup({
      maxClusterRadius: 50, showCoverageOnHover: false, chunkedLoading: true,
      iconCreateFunction: (c) =>
        L.divIcon({ className: "",
          html: `<div class="yf-loves-cluster">${c.getChildCount()}</div>`, iconSize: [34, 34] }),
    });
    for (const s of stops) {
      const where = [s.city, s.state].filter(Boolean).join(", ");
      const m = L.marker([s.lat, s.lng], { icon: STOP_ICONS[s.brand], title: `${s.name}${where ? ` — ${where}` : ""}` });
      m.on("click", () => onSelectStopRef.current?.(s));
      m.addTo(group);
    }
    map.addLayer(group);
    stopLayer.current = group;
    return () => { map.removeLayer(group); };
  }, [map, stops]);

  // Center on a station when one is opened from the list/panel.
  useEffect(() => {
    if (focusStation) {
      map.setView([focusStation.lat, focusStation.lng], Math.max(map.getZoom(), 11), { animate: true });
    }
  }, [map, focusStation]);

  // Truck markers: redrawn when positions or selection change.
  useEffect(() => {
    truckLayer.current?.remove();
    const group = L.layerGroup();
    for (const t of trucks) {
      const when = t.located_at ? new Date(t.located_at).toLocaleString() : "";
      const m = L.marker([t.lat, t.lng], { icon: truckIcon(t, t.id === selectedId), zIndexOffset: 1000 });
      m.bindPopup(`<strong>#${esc(t.unit_number)}</strong>${t.driver ? ` · ${esc(t.driver)}` : ""}` +
        `${t.speed_mph != null ? `<br/>${Math.round(t.speed_mph)} mph` : ""}` +
        `${when ? `<br/><span style="color:#64748b">${esc(when)}</span>` : ""}`);
      m.on("click", () => onSelectTruck(t.id));
      m.addTo(group);
    }
    map.addLayer(group);
    truckLayer.current = group;
    return () => { group.remove(); };
  }, [map, trucks, selectedId, onSelectTruck]);

  // Center on the selected truck.
  const centered = useRef<string | null>(null);
  useEffect(() => {
    const t = trucks.find((x) => x.id === selectedId);
    if (t && centered.current !== selectedId) {
      centered.current = selectedId;
      map.setView([t.lat, t.lng], Math.max(map.getZoom(), 9), { animate: true });
    }
  }, [map, trucks, selectedId]);

  return null;
}

export default function TrackMap({
  trucks, stops, selectedId, onSelectTruck, onSelectStop, focusStation,
}: {
  trucks: TruckPos[];
  stops: TruckStop[];
  selectedId: string | null;
  onSelectTruck: (id: string) => void;
  onSelectStop?: (s: TruckStop) => void;
  focusStation?: TruckStop | null;
}) {
  const center: [number, number] = trucks[0] ? [trucks[0].lat, trucks[0].lng] : [39.5, -96.5];
  return (
    <MapContainer center={center} zoom={trucks[0] ? 6 : 4} className="h-full w-full" scrollWheelZoom>
      <TileLayer
        attribution='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
        url="https://tile.openstreetmap.org/{z}/{x}/{y}.png"
      />
      <Layers trucks={trucks} stops={stops} selectedId={selectedId} onSelectTruck={onSelectTruck}
              onSelectStop={onSelectStop} focusStation={focusStation} />
    </MapContainer>
  );
}
