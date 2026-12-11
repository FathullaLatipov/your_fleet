// Truck-stop amenity keys → short label + emoji, and a canonical display order.
// Only amenities present on a location are ever rendered; unknown keys fall back
// to a title-cased label so new feed values still show up.

export const AMENITY_LABELS: Record<string, string> = {
  truck_parking: "Truck Parking",
  overnight: "Overnight",
  shower: "Shower",
  scales: "Scales",
  restaurant: "Restaurant",
  atm: "ATM",
  pet_area: "Pet Area",
  laundry: "Laundry",
  maintenance: "Maintenance",
  roadside: "Roadside",
  tire_change: "Tire Change",
  oil_change: "Oil Change",
  wifi: "WiFi",
  pm_service: "PM Service",
  roadside_service: "Roadside Service",
  tire_service: "Tire Service",
};

export const AMENITY_ICONS: Record<string, string> = {
  truck_parking: "🅿️",
  overnight: "🛏️",
  shower: "🚿",
  scales: "⚖️",
  restaurant: "🍽️",
  atm: "🏧",
  pet_area: "🐾",
  laundry: "🧺",
  maintenance: "🔧",
  roadside: "🛟",
  tire_change: "🛞",
  oil_change: "🛢️",
  wifi: "📶",
  pm_service: "🛠️",
  roadside_service: "🚨",
  tire_service: "🛞",
};

const AMENITY_ORDER = Object.keys(AMENITY_LABELS);

export function amenityLabel(key: string): string {
  return (
    AMENITY_LABELS[key] ??
    key.replace(/_/g, " ").replace(/\b\w/g, (c) => c.toUpperCase())
  );
}

// Sort amenity keys into the canonical display order, unknown keys last.
export function sortAmenities(keys: string[]): string[] {
  return [...keys].sort((a, b) => {
    const ia = AMENITY_ORDER.indexOf(a);
    const ib = AMENITY_ORDER.indexOf(b);
    return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
  });
}
