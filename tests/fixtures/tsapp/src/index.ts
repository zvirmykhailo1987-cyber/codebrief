export { Cart } from "./cart";
export * from "./util/money";
import { Cart as C } from "./cart";

export function checkout(): string {
  const cart = C.empty().add(1, 10);
  return cart.label();
}
