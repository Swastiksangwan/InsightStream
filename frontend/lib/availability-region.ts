export function normalizeRegion(value?: string | null) {
  const region = value?.trim().toUpperCase();
  return region && /^[A-Z]{2}$/.test(region) ? region : "IN";
}

export function contentRegionHref(contentId: number, region?: string) {
  return `/content/${contentId}${region ? `?region=${normalizeRegion(region)}` : ""}`;
}

export function availabilityDiscoverHref(platform: {
  name: string;
  availability_type?: string | null;
  region_code?: string | null;
}) {
  const params = new URLSearchParams({ platform: platform.name, region: normalizeRegion(platform.region_code) });
  const type = platform.availability_type === "stream" ? "streaming" : platform.availability_type;
  if (type && ["streaming", "rent", "buy", "free", "ads"].includes(type)) {
    params.set("availability_type", type);
  }
  return `/discover?${params}`;
}
