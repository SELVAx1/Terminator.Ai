import { render, screen, within } from "@testing-library/react";
import { describe, it, expect, vi } from "vitest";
import { VerificationResultCard } from "./VerificationResultCard";

const noop = vi.fn();

const ALL_FIVE_COUNTS = {
  confirmed_removed: 10,
  publicly_inaccessible: 3,
  unverified: 7,
  failed_skipped: 2,
  blocked_platforms: 1,
};

function renderCard(counts: Record<string, number>) {
  return render(
    <VerificationResultCard
      payload={{
        campaign_status: "VERIFIED",
        execution_mode: "live",
        counts,
      }}
      onInspectReport={noop}
    />
  );
}

describe("VerificationResultCard — five-box layout", () => {
  it("renders all five count values when all five keys are present", () => {
    renderCard(ALL_FIVE_COUNTS);

    expect(screen.getByText("10")).toBeInTheDocument(); // confirmed_removed
    expect(screen.getByText("3")).toBeInTheDocument();  // publicly_inaccessible
    expect(screen.getByText("7")).toBeInTheDocument();  // unverified
    expect(screen.getByText("2")).toBeInTheDocument();  // failed_skipped
    expect(screen.getByText("1")).toBeInTheDocument();  // blocked_platforms
  });

  it("renders an Unverified box and a Failed / Skipped box", () => {
    renderCard(ALL_FIVE_COUNTS);

    expect(screen.getByTestId("box-unverified")).toBeInTheDocument();
    expect(screen.getByTestId("box-failed")).toBeInTheDocument();
  });

  it("unverified count appears in the Unverified box, not in the Failed / Skipped box", () => {
    renderCard({ ...ALL_FIVE_COUNTS, unverified: 42, failed_skipped: 5 });

    const unverifiedBox = screen.getByTestId("box-unverified");
    const failedBox = screen.getByTestId("box-failed");

    expect(within(unverifiedBox).getByText("42")).toBeInTheDocument();
    expect(within(failedBox).getByText("5")).toBeInTheDocument();
    expect(within(failedBox).queryByText("42")).toBeNull();
  });

  it("unverified defaults to 0 when the key is absent", () => {
    const { unverified: _, ...withoutUnverified } = ALL_FIVE_COUNTS;
    renderCard(withoutUnverified);

    const unverifiedBox = screen.getByTestId("box-unverified");
    expect(within(unverifiedBox).getByText("0")).toBeInTheDocument();
  });

  it("high unverified count never leaks into Failed / Skipped box", () => {
    renderCard({ ...ALL_FIVE_COUNTS, unverified: 999, failed_skipped: 0 });

    const failedBox = screen.getByTestId("box-failed");
    expect(within(failedBox).queryByText("999")).toBeNull();
    expect(within(failedBox).getByText("0")).toBeInTheDocument();
  });
});
