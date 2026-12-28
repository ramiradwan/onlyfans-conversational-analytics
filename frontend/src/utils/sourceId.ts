// Source IDs are bounded in Unicode scalar values, not UTF-16 code units.
export function validSourceId(value: string) {
  return value.isWellFormed() && /^\P{Cc}{1,512}$/u.test(value) && Boolean(value.trim());
}
