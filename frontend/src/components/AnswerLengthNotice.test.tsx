import { render, screen } from "@testing-library/react";
import { describe, expect, it } from "vitest";
import { AnswerLengthNotice } from "./AnswerLengthNotice";

describe("AnswerLengthNotice", () => {
  it("warns when the answer hit the output length limit", () => {
    render(<AnswerLengthNotice incomplete hasError={false} />);
    expect(screen.getByText(/回答可能因长度限制而未完整/)).toBeTruthy();
  });

  it("stays silent for complete answers", () => {
    const { container } = render(<AnswerLengthNotice incomplete={false} hasError={false} />);
    expect(container.textContent).toBe("");
    const missing = render(<AnswerLengthNotice hasError={false} />);
    expect(missing.container.textContent).toBe("");
  });

  it("does not stack on top of an error message", () => {
    const { container } = render(<AnswerLengthNotice incomplete hasError />);
    expect(container.textContent).toBe("");
  });
});