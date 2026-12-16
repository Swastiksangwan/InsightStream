import { PlatformList } from "@/components/PlatformList";
import { RatingList } from "@/components/RatingList";
import { SeriesInfoPanel } from "@/components/SeriesInfoPanel";
import { WatchActionButtons } from "@/components/WatchActionButtons";
import type {
  PlatformAvailability,
  AvailabilityContext,
  RatingsResponse,
  SeriesMetadata,
  WatchStatus,
} from "@/types/content";

type DetailSidebarProps = {
  contentId: number;
  contentType: "movie" | "series";
  initialStatus: WatchStatus;
  initialMessage?: string;
  platforms: PlatformAvailability[];
  availability?: AvailabilityContext | null;
  ratings: RatingsResponse;
  seriesMetadata?: SeriesMetadata | null;
};

export function DetailSidebar({
  contentId,
  contentType,
  initialStatus,
  initialMessage,
  platforms,
  availability,
  ratings,
  seriesMetadata,
}: DetailSidebarProps) {
  return (
    <aside className="detail-sidebar" aria-label="Personal and availability details">
      <WatchActionButtons
        contentId={contentId}
        initialStatus={initialStatus}
        initialMessage={initialMessage}
      />
      <SeriesInfoPanel seriesMetadata={seriesMetadata} />
      <PlatformList platforms={platforms} availability={availability} />
      <RatingList ratings={ratings} contentType={contentType} />
    </aside>
  );
}
