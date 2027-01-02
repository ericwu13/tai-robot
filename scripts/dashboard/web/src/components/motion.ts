/** One short animation, skipped for people who asked for less motion. */
export function animate(
  element: Element | null,
  frames: Keyframe[] | PropertyIndexedKeyframes,
  options: KeyframeAnimationOptions,
) {
  if (!element?.animate || matchMedia("(prefers-reduced-motion: reduce)").matches) return;
  element.animate(frames, options);
}
