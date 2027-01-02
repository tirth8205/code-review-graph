const PRICES = { apple: 3, pear: 4 };

export function priceOf(item) {
  return PRICES[item] ?? 0;
}
