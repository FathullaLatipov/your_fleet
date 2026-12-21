export type Role = "driver" | "provider" | "fleet_manager" | "admin" | "superadmin";

export type ApprovalStatus = "pending" | "approved" | "rejected";

export interface User {
  id: string;
  email: string;
  full_name: string;
  phone: string | null;
  carrier_name: string | null;
  mc_number: string | null;
  dot_number: string | null;
  role: Role;
  approval_status?: ApprovalStatus;
}

/* A user row in the superadmin access panel. */
export interface AdminUser {
  id: string;
  email: string;
  full_name: string;
  phone: string | null;
  carrier_name: string | null;
  role: Role;
  approval_status: ApprovalStatus;
  is_active: boolean;
  email_verified: boolean;
  created_at: string;
  approved_at: string | null;
}

/* "VKL TRUCKING INC · MC 123456 · DOT 7654321" — or null when nothing is set. */
export function carrierLine(u: Pick<User, "carrier_name" | "mc_number" | "dot_number">): string | null {
  const parts = [
    u.carrier_name,
    u.mc_number ? `MC ${u.mc_number}` : null,
    u.dot_number ? `DOT ${u.dot_number}` : null,
  ].filter(Boolean);
  return parts.length ? parts.join(" · ") : null;
}

export interface BusinessListItem {
  id: string;
  name: string;
  category: string;
  city: string | null;
  state: string | null;
  phone: string | null;
  lat: number;
  lng: number;
  rating_avg: number | null;
  rating_count: number;
  partner_status: "none" | "active" | "suspended";
  is_claimed: boolean;
  is_verified: boolean;
  has_active_offer: boolean;
  is_mobile_service: boolean | null;
  accepts_emergency: boolean | null;
  price_from_cents: number | null;
  service_price_cents: number | null;
  photo_path: string | null;
  hours: Record<string, [string, string][]> | null;
  google_rating: number | null;
  google_rating_count: number | null;
  google_primary_type: string | null;
  has_google_photo: boolean;
  views_count: number;
  is_truck_stop: boolean;
  amenities: string[] | null;
  /* OEM truck dealer branch: the makes it carries and the dealer group. */
  is_oem_dealer: boolean;
  oem_brands: string[] | null;
  dealer_group: string | null;
  distance_miles: number | null;
}

export interface BusinessPhoto {
  id: string;
  path: string;
  caption: string | null;
}

export interface Offer {
  id: string;
  title: string;
  offer_type: "fixed_amount" | "percentage" | "negotiated_rate" | "quote_based";
  standard_price_cents: number | null;
  marketplace_price_cents: number | null;
  discount_percent: number | null;
  conditions: string | null;
  min_charge_cents: number | null;
  exclusions: string | null;
  starts_at: string | null;
  expires_at: string | null;
  savings_cents: number | null;
  status?: string;
  business_id?: string;
  created_at?: string;
}

export interface BusinessService {
  id: string;
  service: { id: string; slug: string; name: string };
  standard_price_cents: number | null;
  price_note: string | null;
}

export interface BusinessDetail {
  id: string;
  name: string;
  category: string;
  address_raw: string | null;
  city: string | null;
  state: string | null;
  zip_code: string | null;
  phone: string | null;
  website: string | null;
  lat: number;
  lng: number;
  description: string | null;
  hours: Record<string, [string, string][]> | null;
  is_mobile_service: boolean | null;
  accepts_emergency: boolean | null;
  partner_status: "none" | "active" | "suspended";
  rating_avg: number | null;
  rating_count: number;
  google_rating: number | null;
  google_rating_count: number | null;
  google_place_url: string | null;
  google_primary_type: string | null;
  has_google_photo: boolean;
  views_count: number;
  is_truck_stop: boolean;
  amenities: string[] | null;
  /* OEM truck dealer branch: the makes it carries and the dealer group. */
  is_oem_dealer: boolean;
  oem_brands: string[] | null;
  dealer_group: string | null;
  is_claimed: boolean;
  is_verified: boolean;
  services: BusinessService[];
  offers: Offer[];
  photos: BusinessPhoto[];
}

export const mediaUrl = (path: string): string => {
  const base =
    process.env.NEXT_PUBLIC_API_URL ??
    (process.env.NODE_ENV === "production" ? "" : "http://localhost:8000");
  return `${base}${path}`;
};

export type BookingStatus =
  | "requested" | "quoted" | "accepted" | "confirmed"
  | "in_progress" | "completed" | "cancelled" | "disputed";

export interface Booking {
  id: string;
  business_id: string;
  driver_id: string;
  offer_id: string | null;
  status: BookingStatus;
  urgency: "scheduled" | "emergency";
  issue_description: string;
  truck_info: Record<string, string> | null;
  location_text: string | null;
  preferred_time: string | null;
  quoted_price_cents: number | null;
  quote_note: string | null;
  final_price_cents: number | null;
  commission_amount_cents: number | null;
  provider_payout_cents: number | null;
  version: number;
  created_at: string;
  updated_at: string;
}

export interface Review {
  id: string;
  business_id: string;
  rating: number;
  text: string | null;
  status: string;
  created_at: string;
}

export interface Notification {
  id: string;
  type: string;
  title: string;
  body: string | null;
  data: Record<string, string> | null;
  read_at: string | null;
  created_at: string;
}

export interface Claim {
  id: string;
  business_id: string;
  user_id: string;
  status: "pending" | "approved" | "rejected";
  evidence: string | null;
  review_note: string | null;
  created_at: string;
  reviewed_at: string | null;
}

export interface MapPoint {
  id: string;
  name: string;
  lat: number;
  lng: number;
  city: string | null;
  state: string | null;
  partner_status: "none" | "active" | "suspended";
  has_active_offer: boolean;
  distance_miles?: number | null;
}

export interface SearchResponse {
  total: number;
  items: BusinessListItem[];
  resolved_location: { lat: number; lng: number } | null;
  /* How the free-text search box was interpreted by the server. */
  resolved_query: { mode: "area" | "state" | "category" | "text"; label: string } | null;
}

export const fmtUsd = (cents: number | null | undefined): string =>
  cents == null ? "—" : `$${(cents / 100).toLocaleString("en-US", { maximumFractionDigits: 2 })}`;

// ------------------------------------------------------------------ fleet

export interface Vehicle {
  id: string;
  unit_number: string;
  name: string | null;
  vin: string | null;
  make: string | null;
  model: string | null;
  year: number | null;
  license_plate: string | null;
  state: string | null;
  mc_number: string | null;
  operator_name: string | null;
  ownership: string | null;
  owner_name: string | null;
  trailer_unit: string | null;
  dispatch_status: string | null;
  tags: string | null;
  notes: string | null;
  insurance_expires_at: string | null;
  inspection_expires_at: string | null;
  registration_expires_at: string | null;
  purchase_price_cents: number | null;
  purchase_date: string | null;
  odometer_at_purchase: number | null;
  salvage_value_cents: number | null;
  useful_life_months: number | null;
  depreciation_method: string | null;
  status: "active" | "in_repair" | "inactive" | "sold";
  odometer_miles: number | null;
  odometer_updated_at: string | null;
  odometer_source: string | null;
  samsara_vehicle_id: string | null;
  last_lat: number | null;
  last_lng: number | null;
  last_location_at: string | null;
  maintenance_status: "ok" | "due_soon" | "overdue" | "unknown";
  open_defects: number;
  expenses_total_cents: number;
  warnings: string[];
}

export interface Schedule {
  id: string;
  title: string;
  interval_miles: number | null;
  interval_months: number | null;
  last_done_miles: number | null;
  last_done_at: string | null;
  status: string;
  miles_left: number | null;
  days_left: number | null;
}

export interface Expense {
  id: string;
  category: string;
  description: string;
  amount_cents: number;
  odometer_miles: number | null;
  incurred_at: string;
  booking_id: string | null;
  business_id: string | null;
}

export interface Defect {
  id: string;
  vehicle_id: string;
  source: string;
  pti_id: string | null;
  defect_type: string;
  comment: string | null;
  severity: string | null;
  status: "open" | "in_repair" | "resolved";
  booking_id: string | null;
  reported_at: string;
  suggested_service_slug: string | null;
}

export interface Depreciation {
  method: string;
  purchase_price_cents: number | null;
  salvage_value_cents: number;
  useful_life_months: number | null;
  monthly_cents: number | null;
  annual_cents: number | null;
  months_elapsed: number | null;
  accumulated_cents: number | null;
  net_book_value_cents: number | null;
}

export interface DriverAssignment {
  id: string;
  driver_id: string | null;
  driver_name: string;
  start_date: string;
  end_date: string | null;
  note: string | null;
}

export interface OdometerReading {
  id: string;
  miles: number;
  recorded_at: string;
  source: string;
  note: string | null;
}

export interface VehicleDetail {
  vehicle: Vehicle;
  schedules: Schedule[];
  expenses: Expense[];
  expenses_by_category: Record<string, number>;
  defects: Defect[];
  bookings: Booking[];
  depreciation: Depreciation;
  current_driver: string | null;
  driver_assignments: DriverAssignment[];
  odometer_readings: OdometerReading[];
}

export const EXPENSE_LABELS: Record<string, string> = {
  repair: "Repair",
  parts: "Parts",
  oil_service: "Oil & service",
  tires: "Tires",
  fuel: "Fuel",
  tolls: "Tolls",
  other: "Other",
};

export const CATEGORY_LABELS: Record<string, string> = {
  truck_trailer: "Truck & trailer",
  pickup_auto: "Pickup & auto",
  tire: "Tire service",
  towing: "Towing",
  mobile_mechanic: "Mobile mechanic",
  other: "Other",
};
