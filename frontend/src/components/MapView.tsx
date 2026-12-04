"use client";

import L from "leaflet";
import "leaflet.markercluster";
import { useEffect, useRef } from "react";
import { MapContainer, TileLayer, useMap } from "react-leaflet";

import type { MapPoint } from "@/lib/types";

function pinIcon(b: MapPoint, active: boolean) {
  const variant = active
    ? "yf-pin--active"
    : b.partner_status === "active" && b.has_active_offer
      ? "yf-pin--offer"
      : b.partner_status === "active"
        ? "yf-pin--partner"
        : "";
  const label = b.partner_status === "active" && b.has_active_offer ? "$" : "";
  return L.divIcon({
    className: "",
    html: `<div class="yf-pin ${variant}"><span>${label}</span></div>`,
    iconSize: [26, 26],
    iconAnchor: [13, 24],
    popupAnchor: [0, -22],
  });
}

const esc = (s: string) =>
  s.replace(/[&<>"']/g, (ch) => `&#${ch.charCodeAt(0)};`);

function ClusterLayer({
  items,
  activeId,
  onSelect,
  onAssign,
  profileQuery,
  center,
}: {
  items: MapPoint[];
  activeId: string | null;
  onSelect: (id: string) => void;
  onAssign?: (id: string, name: string) => void;
  profileQuery?: string;
  center?: { lat: number; lng: number } | null;
}) {
  const map = useMap();
  const groupRef = useRef<L.MarkerClusterGroup | null>(null);
  const fitted = useRef("");

  // Recenter on the searched/geocoded point when there are no shops to fit to —
  // so a located-but-empty area still shows the right place, not the whole US.
  useEffect(() => {
    if (!center || items.length) return;
    map.setView([center.lat, center.lng], 10);
  }, [center, items.length, map]);

  useEffect(() => {
    const group = L.markerClusterGroup({
      maxClusterRadius: 44,
      chunkedLoading: true,
      showCoverageOnHover: false,
      iconCreateFunction: (cluster) =>
        L.divIcon({
          className: "",
          html: `<div class="yf-cluster" style="width:100%;height:100%">${cluster.getChildCount()}</div>`,
          iconSize: [36, 36],
        }),
    });
    map.addLayer(group);
    groupRef.current = group;
    return () => {
      map.removeLayer(group);
    };
  }, [map]);

  useEffect(() => {
    const group = groupRef.current;
    if (!group) return;
    group.clearLayers();
    for (const b of items) {
      const marker = L.marker([b.lat, b.lng], { icon: pinIcon(b, b.id === activeId) });
      // Popup is a DOM node so the assign action can be a real click handler.
      const popup = document.createElement("div");
      popup.innerHTML =
        `<strong>${esc(b.name)}</strong><br/>` +
        `${b.city ? esc(`${b.city}, ${b.state ?? ""}`) : esc(b.state ?? "")}` +
        `${b.distance_miles != null ? ` · ${b.distance_miles} mi` : ""}<br/>` +
        `<a href="/business/${b.id}${profileQuery ?? ""}">View profile</a>`;
      if (onAssign) {
        const btn = document.createElement("button");
        btn.textContent = "Assign this shop";
        btn.className = "btn mt-1.5 block !px-2.5 !py-1 !text-xs";
        btn.onclick = () => onAssign(b.id, b.name);
        popup.appendChild(btn);
      }
      marker.bindPopup(popup);
      marker.on("click", () => onSelect(b.id));
      group.addLayer(marker);
    }
    const key = items.map((i) => i.id).join(",");
    if (items.length && key !== fitted.current) {
      fitted.current = key;
      const bounds = L.latLngBounds(items.map((i) => [i.lat, i.lng] as [number, number]));
      map.fitBounds(bounds.pad(0.15), { maxZoom: 12 });
    }
  }, [items, activeId, map, onSelect, onAssign, profileQuery]);

  return null;
}

export default function MapView({
  items,
  activeId,
  onSelect,
  onAssign,
  profileQuery,
  center,
}: {
  items: MapPoint[];
  activeId: string | null;
  onSelect: (id: string) => void;
  onAssign?: (id: string, name: string) => void;
  profileQuery?: string;
  center?: { lat: number; lng: number } | null;
}) {
  return (
    <MapContainer center={[39.5, -96.5]} zoom={4} className="h-full w-full" scrollWheelZoom>
      <TileLayer
        attribution='&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'
        url="https://tile.openstreetmap.org/{z}/{x}/{y}.png"
      />
      <ClusterLayer items={items} activeId={activeId} onSelect={onSelect}
                    onAssign={onAssign} profileQuery={profileQuery} center={center} />
    </MapContainer>
  );
}
