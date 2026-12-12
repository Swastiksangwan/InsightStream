import Link from "next/link";
import type { AvailabilityContext, PlatformAvailability } from "@/types/content";
import { availabilityDiscoverHref } from "@/lib/availability-region";
import { getAvailabilityDisplay } from "@/lib/availability-display";

type PlatformListProps = {
  platforms: PlatformAvailability[];
  availability?: AvailabilityContext | null;
};

const availabilityLabels: Record<string, string> = {
  streaming: "Streaming",
  rent: "Rent",
  buy: "Buy",
  ads: "Ads",
  free: "Free",
};

const platformDisplayLabels: Record<string, string> = {
  "vi movies and tv": "VI Movies & TV",
  "apple tv amazon channel": "Apple TV Channel",
  "discovery+ amazon channel": "Discovery+ Channel",
};

function normalizePlatformDisplayName(name: string) {
  const compactName = name.trim().replace(/\s+/g, " ");
  const mappedName = platformDisplayLabels[compactName.toLowerCase()];

  if (mappedName) {
    return mappedName;
  }

  return compactName;
}

function groupPlatforms(platforms: PlatformAvailability[]) {
  return platforms.reduce<Record<string, PlatformAvailability[]>>((groups, platform) => {
    const key = platform.availability_type || "available";
    groups[key] = groups[key] || [];
    groups[key].push(platform);
    return groups;
  }, {});
}

function availabilityGroupLabel(type: string, items: PlatformAvailability[]) {
  const normalizedTypes = new Set(
    items
      .map((item) => item.availability_type?.trim().toLowerCase())
      .filter((value): value is string => Boolean(value)),
  );

  if (normalizedTypes.has("buy") && normalizedTypes.has("rent")) {
    return "Buy / Rent";
  }

  return availabilityLabels[type] || type;
}

export function PlatformList({ platforms, availability }: PlatformListProps) {
  const display = getAvailabilityDisplay(platforms, availability);
  const groupedPlatforms = groupPlatforms(platforms);
  const groupOrder = ["streaming", "rent", "buy", "free", "ads"];
  const groups = Object.entries(groupedPlatforms).sort(([left], [right]) => {
    const rank = (type: string) => groupOrder.includes(type) ? groupOrder.indexOf(type) : groupOrder.length;
    return rank(left) - rank(right);
  });

  return (
    <section className="detail-panel availability-panel" aria-label="Regional availability">
      <div className="availability-header">
        <h2>Availability</h2>
        {display.country ? <span className="availability-region">{display.country}</span> : null}
      </div>
      <p className="availability-freshness">
        {display.verifiedAt ? <time dateTime={display.verifiedAt}>{display.freshness}</time> : display.freshness}
      </p>
      {display.fallback ? <p className="availability-fallback">{display.fallback}</p> : null}

      {display.hasOffers ? <div className="availability-groups">
        {groups.map(([type, items]) => (
          <div className="availability-group" key={type}>
            <h3>{availabilityGroupLabel(type, items)}</h3>
            <div className="availability-list">
              {items.map((platform) => (
                <Link
                  className="availability-link"
                  href={availabilityDiscoverHref(platform)}
                  key={`${platform.name}-${platform.availability_type}-${platform.region_code || "legacy"}`}
                  aria-label={`Discover ${normalizePlatformDisplayName(platform.name)} titles${platform.region_code ? ` in ${platform.region_code}` : ""} · ${availabilityGroupLabel(type, items)}`}
                >
                  {normalizePlatformDisplayName(platform.name)}
                </Link>
              ))}
            </div>
          </div>
        ))}
      </div> : <p className="availability-empty">{display.emptyMessage}</p>}
      <footer className="availability-footer">
        <span><a href="https://www.justwatch.com/">JustWatch</a> via <a href="https://www.themoviedb.org/">TMDb</a></span>
        {availability?.source_url ? <a href={availability.source_url}>Regional source <span aria-hidden="true">↗</span></a> : null}
      </footer>
    </section>
  );
}
