import formatEUR, { withVat as vat } from "./util/money";
import * as money from "./util/money.js";

export class Base {
  describe(): string {
    return "base";
  }
  total(): number {
    return 0;
  }
}

export class Cart extends Base {
  private lines: Array<[number, number]> = [];

  add(qty: number, price: number): this {
    this.lines.push([qty, price]);
    return this;
  }

  total(): number {
    return vat(this.lines.reduce((s, [q, p]) => s + q * p, 0));
  }

  label(): string {
    return formatEUR(this.total()) + " " + this.describe();
  }

  rounded(): number {
    return money.round2(super.total());
  }

  static empty(): Cart {
    return new Cart();
  }
}
