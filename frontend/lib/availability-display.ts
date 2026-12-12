import type { AvailabilityContext, PlatformAvailability } from "../types/content";

const regionLabels: Record<string, string> = { IN: "India", US: "US" };

function regionLabel(region?: string | null) {
  return region ? regionLabels[region.toUpperCase()] || region.toUpperCase() : null;
}

export function getAvailabilityDisplay(
  platforms: PlatformAvailability[],
  availability?: AvailabilityContext | null,
) {
  const regions = [...new Set(platforms.map((platform) => platform.region_code).filter(Boolean))];
  const country = regionLabel(availability?.displayed_region) || regions.map(regionLabel).join(", ") || null;
  const requestedCountry = regionLabel(availability?.requested_region);
  const timestamp = availability?.last_verified_at;
  const parsed = timestamp ? new Date(timestamp) : null;
  const verifiedDate = parsed && !Number.isNaN(parsed.getTime())
    ? new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" }).format(parsed)
    : null;
  // TMDb's empty state cannot hide another source's actual regional offers.
  // Regional/legacy filtering remains the backend's responsibility.
  const hasOffers = platforms.length > 0;
  const verifiedEmpty = Boolean(verifiedDate && availability?.successful_empty && !hasOffers);
  const hasUnverifiedOffers = Boolean(verifiedDate && platforms.some((platform) => platform.source_name !== "tmdb"));
  const failed = availability?.last_status === "failed";
  const incomplete = availability?.last_status === "incomplete";
  const latestIssue = failed ? "Latest provider check failed" : incomplete ? "Latest provider check incomplete" : null;

  let freshness = latestIssue
    ? `${latestIssue} · ${verifiedDate ? `Last verified ${verifiedDate}` : hasOffers ? "Offers unverified" : "Availability unknown"}`
    : verifiedDate ? `Verified ${verifiedDate}`
    : hasOffers ? "Historical listing · Not recently verified" : "Not yet verified";
  if (hasUnverifiedOffers) {
    freshness = `${latestIssue ? `${latestIssue} · ` : ""}TMDb verified ${verifiedDate} · Other listings unverified`;
  }

  return {
    country,
    verifiedDate,
    verifiedAt: verifiedDate ? timestamp : null,
    verifiedEmpty,
    hasOffers,
    hasUnverifiedOffers,
    latestIssue,
    freshness,
    fallback: availability?.is_fallback
      ? `Showing ${country || "another region"} offers · ${requestedCountry || "Different region"} requested`
      : null,
    emptyMessage: verifiedEmpty
      ? `No offers listed${country ? ` for ${country}` : ""} at the last verified check.`
      : `No availability information${country ? ` for ${country}` : " for this region"}.`,
  };
}

// Access facts must describe the displayed scope, not an older generated India summary.
export function availabilityAccessText(
  platforms: PlatformAvailability[],
  availability?: AvailabilityContext | null,
) {
  const display = getAvailabilityDisplay(platforms, availability);
  const location = display.country ? ` in ${display.country}` : "";
  let text: string;

  if (!display.hasOffers) {
    text = display.verifiedEmpty ? `No offers listed${location} at last check` : `Availability unknown${location}`;
  } else {
    const types = new Set(platforms.map((platform) => platform.availability_type));
    const access = types.has("streaming") || types.has("stream") ? "Streaming"
      : types.has("free") ? "Free offers"
      : types.has("ads") ? "Ad-supported offers"
      : types.has("rent") && types.has("buy") ? "Rent / buy"
      : types.has("rent") ? "Rent" : types.has("buy") ? "Buy" : "Offers";
    text = `${access} listed${location}`;
  }

  if (display.latestIssue) {
    text += availability?.last_status === "failed" ? " · Last check failed" : " · Last check incomplete";
  } else if (display.hasUnverifiedOffers) {
    text += " · Includes unverified listings";
  } else if (display.verifiedDate) {
    text += ` · Verified ${display.verifiedDate}`;
  } else if (display.hasOffers) {
    text += " · Historical";
  }
  if (availability?.is_fallback) {
    text += ` · Fallback for ${regionLabel(availability.requested_region) || "requested region"}`;
  }
  return text;
}
