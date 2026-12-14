import { Cart, checkout, round2 } from "../src";

describe("Cart", () => {
  it("adds VAT to the total", () => {
    expect(new Cart().add(2, 5).total()).toBe(12.2);
  });

  test("checkout labels in EUR", () => {
    expect(checkout()).toContain("EUR");
  });
});

it("rounds", () => {
  expect(round2(1.005)).toBe(1);
});
