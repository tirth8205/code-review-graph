import { priceOf } from './price.js';

export class Cart {
  constructor() {
    this.items = [];
  }

  add(item) {
    this.items.push(item);
  }

  total() {
    return this.items.reduce((sum, item) => sum + priceOf(item), 0);
  }
}

export function emptyCart() {
  return new Cart();
}
