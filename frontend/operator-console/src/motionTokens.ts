import type { Transition, Variants } from "motion/react";

/**
 * Route and panel transitions use Motion; hover, press, color, and focus use CSS.
 * Positional variants include opacity for reduced-motion preferences.
 */
export const easeOut: Transition["ease"] = [0.23, 1, 0.32, 1];

export const routeTransition: Transition = { duration: 0.14, ease: easeOut };

export const panelTransition: Transition = { duration: 0.2, ease: easeOut };

export const groupTransition: Transition = { duration: 0.18, ease: easeOut };

/**
 * Routes fade in without spatial movement to keep sidebar navigation responsive.
 */
export const routeVariants: Variants = {
  hidden: { opacity: 0 },
  visible: { opacity: 1 }
};

/** Panels rise a few pixels on entry. */
export const panelVariants: Variants = {
  hidden: { opacity: 0, y: 6 },
  visible: { opacity: 1, y: 0 }
};

export const listItemVariants: Variants = {
  hidden: { opacity: 0, y: 4 },
  visible: { opacity: 1, y: 0 }
};

/**
 * Settings groups fade out faster than they enter.
 */
export const groupVariants: Variants = {
  hidden: { opacity: 0 },
  visible: { opacity: 1, transition: { duration: 0.18, ease: easeOut } },
  exit: { opacity: 0, transition: { duration: 0.08, ease: easeOut } }
};
