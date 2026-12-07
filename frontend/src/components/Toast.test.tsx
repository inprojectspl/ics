import { act, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { ToastProvider, useToast } from "./Toast";

function Trigger({ withAction = false }: { withAction?: boolean }) {
  const { toast } = useToast();
  return (
    <button
      type="button"
      onClick={() =>
        toast("Saved", "success", withAction ? { label: "Undo", onClick: () => {} } : undefined)
      }
    >
      show
    </button>
  );
}

describe("ToastProvider", () => {
  beforeEach(() => {
    vi.useFakeTimers();
  });
  afterEach(() => {
    vi.useRealTimers();
  });

  it("shows a toast and takes it away after its time and the exit animation", () => {
    render(
      <ToastProvider>
        <Trigger />
      </ToastProvider>,
    );

    fireEvent.click(screen.getByText("show"));
    expect(screen.getByText("Saved")).toBeInTheDocument();

    act(() => {
      vi.advanceTimersByTime(3500 + 180);
    });
    expect(screen.queryByText("Saved")).not.toBeInTheDocument();
  });

  it("keeps a toast with an action longer", () => {
    render(
      <ToastProvider>
        <Trigger withAction />
      </ToastProvider>,
    );

    fireEvent.click(screen.getByText("show"));
    act(() => {
      vi.advanceTimersByTime(3500 + 180);
    });
    expect(screen.getByText("Saved")).toBeInTheDocument();

    act(() => {
      vi.advanceTimersByTime(8000);
    });
    expect(screen.queryByText("Saved")).not.toBeInTheDocument();
  });

  it("leaves no timer behind when the provider goes away", () => {
    // A timer that fires after the provider (or the test environment) is gone
    // would update state that no longer exists.
    const { unmount } = render(
      <ToastProvider>
        <Trigger />
      </ToastProvider>,
    );
    fireEvent.click(screen.getByText("show"));
    expect(vi.getTimerCount()).toBeGreaterThan(0);

    unmount();

    expect(vi.getTimerCount()).toBe(0);
  });

  it("leaves no timer behind when it goes away during the exit animation", () => {
    const { unmount } = render(
      <ToastProvider>
        <Trigger />
      </ToastProvider>,
    );
    fireEvent.click(screen.getByText("show"));
    act(() => {
      vi.advanceTimersByTime(3500);
    });
    expect(vi.getTimerCount()).toBeGreaterThan(0);

    unmount();

    expect(vi.getTimerCount()).toBe(0);
  });
});
