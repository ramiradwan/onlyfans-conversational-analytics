import type { AlertProps } from '@mui/material/Alert';
import type { ButtonProps } from '@mui/material/Button';
import type { ChipProps } from '@mui/material/Chip';
import { createTheme, type CSSObject, type PaletteOptions, type Theme } from '@mui/material/styles';
import type {} from '@mui/material/themeCssVarsAugmentation';

import {
  brandPalette,
  brandTypography,
  componentTokens,
  effectTokens,
  layoutTokens,
  semanticColorSchemes,
  semanticIntents,
  shape,
  typography,
} from './generated/tokens';
import './readShapes.css';

type SchemeTokens =
  | typeof semanticIntents.light
  | typeof semanticIntents.dark;

const { duration, easing, pressScale } = effectTokens.motion;

function milliseconds(value: string): number {
  return Number.parseInt(value, 10);
}

/** Transition shorthand for the given properties on one motion step. */
function transition(properties: readonly string[], step: keyof typeof duration = 'fast'): string {
  return properties
    .map((property) => `${property} ${duration[step]} ${easing.standard}`)
    .join(', ');
}

// MUI adapts Bridge intents; compatibility names retain their existing values.
function buildPalette(scheme: SchemeTokens, contrastThreshold: number): PaletteOptions {
  return {
    contrastThreshold,
    primary: scheme.action.primary,
    secondary: scheme.action.secondary,
    accent: scheme.legacy.accent,
    calm: scheme.legacy.calm,
    success: scheme.feedback.success,
    warning: { ...scheme.feedback.warning, ...componentTokens.statusWarning[scheme === semanticIntents.dark ? 'dark' : 'light'] },
    error: scheme.feedback.error,
    info: scheme.feedback.info,
    measurement: scheme.measurement,
    brand: scheme.brand,
    sentiment: scheme.sentiment,
    background: { default: scheme.surface.canvas, paper: scheme.surface.paper },
    text: scheme.text,
    divider: scheme.surface.divider,
    // The theme lays a tint over a fill. Without this, MUI would replace the fill with a colour of its own.
    action: { ...scheme.action.state, hoverOpacity: 0 },
    placeholder: scheme.surface.placeholder,
    surface: {
      textStroke: componentTokens.readShape[scheme === semanticIntents.dark ? 'dark' : 'light'].textStroke,
      subtle: scheme.surface.subtle, glass: scheme.surface.glass,
      controlBorder: scheme.surface.controlBorder, scrollbarThumb: scheme.surface.scrollbarThumb,
      elevation: scheme.surface.elevation, overlay: scheme.surface.overlay,
      rim: scheme.surface.rim, glow: scheme.surface.glow,
      dominant: scheme.surface.dominant,
      tooltip: scheme.surface.tooltip,
      avatar: scheme.surface.avatar,
      trust: scheme.surface.trust,
      segment: scheme.surface.segment,
      recency: scheme.surface.recency,
      error: scheme.surface.error, feedback: scheme.surface.feedback, metric: scheme.surface.metric,
    },
    communication: scheme.communication,
    chart: scheme.chart,
  };
}

function rim(theme: Theme) {
  return {
    '&::before': {
      background: theme.vars.palette.surface.rim,
      borderRadius: 'inherit',
      content: '""',
      inset: 0,
      mask: 'linear-gradient(#000 0 0) content-box, linear-gradient(#000 0 0)',
      maskComposite: 'exclude',
      padding: effectTokens.borders.thin,
      pointerEvents: 'none',
      position: 'absolute' as const,
    },
  };
}

/** Opaque content surface: tonal separation from the canvas with a hairline rim. */
function surfaceEffect(theme: Theme) {
  return {
    border: 'none',
    borderRadius: `${componentTokens.MuiPaper.borderRadius}px`,
    boxShadow: theme.vars.palette.surface.elevation,
    position: 'relative' as const,
    ...rim(theme),
  };
}

/** Floating layer above content: menus, popovers, dialogs and navigation chrome. */
function overlayEffect(theme: Theme) {
  return {
    boxShadow: theme.vars.palette.surface.overlay,
    ...rim(theme),
  };
}

/**
 * The look of a control that is pointed at. A touch screen has no pointer, and a tap would leave its target in this look.
 * The label of a checkbox or a radio button is part of it.
 */
const pointed = (look: CSSObject, part = ''): CSSObject => ({
  // eslint-disable-next-line no-restricted-syntax -- The one place for it.
  '@media (hover: hover)': { [`&:hover${part}, :where(label:hover:not(.Mui-disabled)) &${part}`]: look },
});

/** Pointed at, focused from the keyboard and pressed. */
export const interaction = (look: CSSObject, pressed = look, part = ''): CSSObject => ({
  ...pointed(look, part),
  [`&.Mui-focusVisible${part}`]: look,
  [`&:active${part}`]: pressed,
});

/** For a scroll area whose controls stand at its edge: room for the ring, which the area would cut off. */
export const ringRoom = { mx: `calc(-1 * (${effectTokens.focus.width} + ${effectTokens.focus.offset}))`, px: `calc(${effectTokens.focus.width} + ${effectTokens.focus.offset})` };

/** The tints lie over the fill of an element, whatever that fill is. A surface that needs other tints sets the variables of these two colours. */
const tints = ({ vars: { palette: { action } } }: Theme, part?: string) => {
  const [look, pressed] = [action.hover, action.pressed].map((color) => ({ backgroundImage: `linear-gradient(${color}, ${color})` }));
  return interaction(look, pressed, part);
};
const noTint = { '--bridge-palette-action-hover': 'transparent' };

/** The step of an accent away from the page or the words on it: darker in light, lighter in dark. */
const nextStep = (theme: Theme, color: ButtonProps['color'] | ChipProps['color'], paint: (step: string) => CSSObject) => {
  if (!color || color === 'inherit' || color === 'default') return {};
  return { ...paint(theme.vars.palette[color].dark), ...theme.applyStyles('dark', paint(theme.vars.palette[color].light)) };
};

/** A row of a list or a menu keeps its fill under the tint, chosen or not. */
const rowFill = (theme: Theme) => ({
  ...pointed({ backgroundColor: 'transparent' }),
  '&&.Mui-selected': { backgroundColor: theme.vars.palette.action.selected },
});

/** Standard alert: a paper surface tinted by the feedback tone, with body text at full contrast. */
function feedbackSurface(theme: Theme, tone: NonNullable<AlertProps['severity']>) {
  const main = theme.vars.palette[tone].main;
  const paper = theme.vars.palette.background.paper;
  const { toneBorder, toneFill } = componentTokens.MuiAlert;
  // Mixing with transparent keeps the tone's hue; the paper beneath keeps the surface opaque.
  const fill = `color-mix(in oklch, ${main} ${toneFill}, transparent)`;
  return {
    backgroundColor: paper,
    backgroundImage: `linear-gradient(${fill}, ${fill})`,
    border: `${effectTokens.borders.thin} solid color-mix(in oklch, ${main} ${toneBorder}, transparent)`,
    color: theme.vars.palette.text.primary,
    '& .MuiAlert-icon': { color: main },
  };
}

/** ThemeProvider color scheme props; the first-paint head script in the HTML entries mirrors them. */
export const colorSchemeProps = { defaultMode: 'light' } as const;

export const theme = createTheme({
  cssVariables: {
    cssVarPrefix: 'bridge',
    colorSchemeSelector: 'data-mui-color-scheme',
    nativeColor: true,
  },
  brandPalette,
  brandTypography,
  colorSchemes: {
    light: { palette: buildPalette(semanticIntents.light, semanticColorSchemes.light.contrastThreshold) },
    dark: { palette: buildPalette(semanticIntents.dark, semanticColorSchemes.dark.contrastThreshold) },
  },
  spacing: layoutTokens.spacingUnit,
  breakpoints: { values: layoutTokens.breakpoints },
  zIndex: layoutTokens.zIndex,
  shape,
  typography,
  // MUI draws this ring on everything the keyboard reaches, and inside the element where a parent would clip it.
  focusVisible: { outlineWidth: effectTokens.focus.width, outlineOffset: effectTokens.focus.offset, boxShadow: undefined },
  transitions: {
    duration: {
      shortest: milliseconds(duration.fast),
      shorter: milliseconds(duration.fast),
      short: milliseconds(duration.standard),
      standard: milliseconds(duration.standard),
      complex: milliseconds(duration.spatial),
      enteringScreen: milliseconds(duration.standard),
      leavingScreen: milliseconds(duration.fast),
    },
    easing: {
      easeInOut: easing.standard,
      easeOut: easing.enter,
      easeIn: easing.exit,
      sharp: easing.standard,
    },
  },
  effects: {
    ambientGlow: (theme: Theme) => ({
      backgroundImage: theme.vars.palette.surface.glow,
    }),
    cardBorder: surfaceEffect,
    chartFrame: surfaceEffect,
    glassmorphism: (theme: Theme) => ({
      backdropFilter: effectTokens.glassmorphism.backdropFilter,
      backgroundColor: theme.vars.palette.surface.glass,
      WebkitBackdropFilter: effectTokens.glassmorphism.backdropFilter,
    }),
    headerBorder: (theme: Theme) => ({
      boxShadow: `inset 0 -${effectTokens.borders.thin} 0 ${theme.vars.palette.divider}`,
    }),
    overlay: overlayEffect,
    sideBorder: overlayEffect,
  },
  components: {
    MuiAlert: {
      styleOverrides: {
        standard: ({ ownerState, theme }: { ownerState: AlertProps; theme: Theme }) =>
          feedbackSurface(theme, ownerState.color ?? ownerState.severity ?? 'success'),
      },
    },
    MuiCollapse: {
      defaultProps: {
        timeout: {
          enter: milliseconds(duration.standard),
          exit: milliseconds(duration.fast),
        },
        easing: {
          enter: easing.enter,
          exit: easing.exit,
        },
      },
    },
    MuiButtonBase: {
      // The tints and the ring say what a ripple would, and keep the words readable.
      defaultProps: { disableRipple: true },
      styleOverrides: {
        root: ({ theme }: { theme: Theme }) => ({
          ...tints(theme),
          // It keeps the focus while it waits, and does nothing. MUI does the same for its own disabled controls.
          '&[aria-disabled="true"]': { ...noTint, '--bridge-palette-action-pressed': 'transparent', pointerEvents: 'none' },
          // The link to the page or section that is open.
          'a&[aria-current]': {
            backgroundColor: theme.vars.palette.action.current,
            color: theme.vars.palette.action.selectedForeground,
          },
        }),
      },
    },
    MuiButton: {
      defaultProps: { disableElevation: true },
      styleOverrides: {
        root: ({ ownerState, theme }: { ownerState: ButtonProps; theme: Theme }) => [{
          borderRadius: `${componentTokens.MuiButton.borderRadius}px`,
          transition: transition(['background-color', 'border-color', 'color', 'transform']),
          '&:active': {
            transform: `scale(${componentTokens.MuiButton.activeScale})`,
          },
        }, interaction(nextStep(theme, ownerState.color, (step) => ({
          '--variant-containedBg': step, '--variant-outlinedColor': step, '--variant-textColor': step,
        })))],
        // The step of a solid fill already shows the pointer.
        contained: noTint,
        // Outlined buttons rest on the control border, and keyboard focus draws one line over it.
        outlined: ({ theme }: { theme: Theme }) => ({
          '--variant-outlinedBorder': theme.vars.palette.surface.controlBorder,
          '&.Mui-focusVisible': { outlineOffset: '-' + effectTokens.borders.thin },
        }),
        sizeLarge: { minHeight: 48, paddingInline: 22 },
      },
    },
    MuiCard: {
      styleOverrides: {
        root: ({ theme }: { theme: Theme }) => ({
          backgroundImage: 'none',
          ...surfaceEffect(theme),
        }),
      },
    },
    MuiChip: {
      styleOverrides: {
        // Pressing goes down, and MUI's shadow would lift it.
        root: { fontWeight: brandTypography.weights.medium, '&:active': { boxShadow: 'none' } },
        // MUI's own fill for a chip that is pointed at would stay after a tap, so both kinds say theirs with more weight.
        filled: ({ ownerState: { color }, theme }: { ownerState: ChipProps; theme: Theme }) => color && color !== 'default' && ({
          ...noTint,
          '&&.MuiChip-clickable': { backgroundColor: theme.vars.palette[color].main, ...interaction(nextStep(theme, color, (step) => ({ backgroundColor: step }))) },
        }),
        // Clickable outlined chips rest on the control border, and keyboard focus draws one line over it.
        outlined: ({ theme }: { theme: Theme }) => ({
          '&&.MuiChip-clickable': {
            backgroundColor: 'transparent',
            borderColor: theme.vars.palette.surface.controlBorder,
            '&.Mui-focusVisible': { outlineOffset: '-' + effectTokens.borders.thin },
          },
        }),
      },
    },
    MuiDialog: {
      styleOverrides: {
        paper: ({ theme }: { theme: Theme }) => ({
          borderRadius: `${componentTokens.MuiPaper.borderRadius}px`,
          ...overlayEffect(theme),
        }),
      },
    },
    MuiIconButton: {
      styleOverrides: {
        root: {
          borderRadius: `${componentTokens.MuiButton.borderRadius}px`,
          transition: transition(['background-color', 'color', 'transform']),
          '&:active': {
            transform: `scale(${pressScale})`,
          },
        },
      },
    },
    MuiLinearProgress: {
      styleOverrides: {
        root: { borderRadius: layoutTokens.radius.pill, height: 6 },
        bar: { borderRadius: layoutTokens.radius.pill },
      },
    },
    MuiLink: {
      styleOverrides: {
        root: ({ theme }: { theme: Theme }) => ({ '&:active': nextStep(theme, 'primary', (color) => ({ color })) }),
      },
    },
    MuiListItemButton: {
      styleOverrides: {
        root: ({ theme }: { theme: Theme }) => ({
          borderRadius: `${componentTokens.MuiListItemButton.borderRadius}px`,
          transition: transition(['background-color', 'color', 'transform']),
          '&:active': {
            transform: `scale(${componentTokens.MuiListItemButton.activeScale})`,
          },
          ...rowFill(theme),
        }),
      },
    },
    MuiMenuItem: {
      styleOverrides: { root: ({ theme }: { theme: Theme }) => rowFill(theme) },
    },
    MuiOutlinedInput: {
      styleOverrides: {
        // Fields rest on the control border, and MUI's touch reset of the hover colour uses it too.
        root: ({ theme }: { theme: Theme }) => ({
          '@media (hover: none)': {
            // eslint-disable-next-line no-restricted-syntax -- It takes a look away.
            '&:hover .MuiOutlinedInput-notchedOutline': { borderColor: theme.vars.palette.surface.controlBorder },
          },
        }),
        notchedOutline: ({ theme }: { theme: Theme }) => ({
          borderColor: theme.vars.palette.surface.controlBorder,
        }),
      },
    },
    MuiPaper: {
      defaultProps: { elevation: 0 },
      styleOverrides: {
        root: { backgroundImage: 'none' },
        rounded: { borderRadius: `${componentTokens.MuiPaper.borderRadius}px` },
        outlined: ({ theme }: { theme: Theme }) => ({
          border: effectTokens.borders.thin + ' solid ' + theme.vars.palette.divider,
        }),
      },
    },
    MuiPopover: {
      styleOverrides: {
        paper: ({ theme }: { theme: Theme }) => ({
          borderRadius: `${componentTokens.MuiMenu.borderRadius}px`,
          ...overlayEffect(theme),
        }),
      },
    },
    MuiSkeleton: {
      defaultProps: {
        animation: false,
      },
      styleOverrides: {
        root: ({ theme }: { theme: Theme }) => ({
          backgroundColor: theme.vars.palette.placeholder,
          '@media (prefers-reduced-motion: reduce)': {
            animation: 'none',
            '&::after': { animation: 'none' },
          },
        }),
      },
    },
    MuiSwitch: {
      styleOverrides: {
        root: {
          width: componentTokens.MuiSwitch.trackWidth,
          height: componentTokens.MuiSwitch.trackHeight,
          padding: 0,
          overflow: 'visible',
        },
        // Off, a control-border outline and thumb keep 3:1 against the surface. On, the accent fills the track.
        switchBase: ({ theme }: { theme: Theme }) => ({
          padding: 0,
          margin: (componentTokens.MuiSwitch.trackHeight - componentTokens.MuiSwitch.thumbSize) / 2,
          transition: transition(['transform']),
          // The track shows the tints, since the thumb covers the control itself.
          '&&': { backgroundImage: 'none' },
          ...tints(theme, ' + .MuiSwitch-track'),
          '& .MuiSwitch-thumb': { backgroundColor: theme.vars.palette.surface.controlBorder },
          '&.Mui-checked': {
            transform: `translateX(${componentTokens.MuiSwitch.trackWidth - componentTokens.MuiSwitch.trackHeight}px)`,
            '& .MuiSwitch-thumb': { backgroundColor: theme.vars.palette.primary.contrastText },
            '& + .MuiSwitch-track, &.Mui-disabled + .MuiSwitch-track': {
              backgroundColor: theme.vars.palette.primary.main,
              borderColor: theme.vars.palette.primary.main,
              ...noTint,
            },
            ...interaction(nextStep(theme, 'primary', (step) => ({ backgroundColor: step, borderColor: step })), undefined, ' + .MuiSwitch-track'),
          },
          '&.Mui-disabled .MuiSwitch-thumb': { opacity: 0.6 },
          '&.Mui-disabled + .MuiSwitch-track': { backgroundColor: theme.vars.palette.surface.subtle, opacity: 0.38 },
        }),
        thumb: {
          width: componentTokens.MuiSwitch.thumbSize,
          height: componentTokens.MuiSwitch.thumbSize,
          boxShadow: 'none',
        },
        track: ({ theme }: { theme: Theme }) => ({
          boxSizing: 'border-box',
          borderRadius: componentTokens.MuiSwitch.trackHeight / 2,
          border: `${effectTokens.borders.thin} solid ${theme.vars.palette.surface.controlBorder}`,
          backgroundColor: theme.vars.palette.surface.subtle,
          transition: transition(['background-color', 'border-color', 'opacity']),
        }),
      },
    },
    MuiTab: {
      styleOverrides: {
        root: ({ theme }: { theme: Theme }) => ({ '&.Mui-selected': { color: theme.vars.palette.action.selectedForeground } }),
      },
    },
    MuiTableCell: {
      styleOverrides: {
        root: { fontVariantNumeric: brandTypography.numeric },
      },
    },
    MuiToggleButtonGroup: {
      styleOverrides: {
        root: ({ theme }: { theme: Theme }) => ({
          backgroundColor: theme.vars.palette.surface.segment.track,
          border: `1px solid ${theme.vars.palette.divider}`,
          borderRadius: `${componentTokens.segmentedControl.trackRadius}px`,
          padding: componentTokens.segmentedControl.padding,
          gap: componentTokens.segmentedControl.padding,
          '& .MuiToggleButton-root': {
            border: 0, margin: 0,
            borderRadius: `${componentTokens.segmentedControl.segmentRadius}px`,
          },
        }),
      },
    },
    MuiToggleButton: {
      styleOverrides: {
        root: ({ theme }: { theme: Theme }) => ({
          ...theme.typography.caption,
          fontWeight: brandTypography.weights.medium,
          color: theme.vars.palette.text.secondary,
          textTransform: 'none',
          '&&.Mui-selected': {
            backgroundColor: theme.vars.palette.surface.segment.selected,
            color: theme.vars.palette.text.primary,
            boxShadow: theme.vars.palette.surface.segment.elevation,
            fontWeight: brandTypography.weights.semibold,
            // Its fill sets it off from the track, and in light a tint would bring the two together.
            ...noTint,
            ...pointed({ color: theme.vars.palette.action.selectedForeground }),
          },
          // Inside the segment, clear of the edge of the track.
          '&.Mui-focusVisible': { outlineOffset: '-' + effectTokens.focus.offset },
          '&.Mui-disabled': { color: theme.vars.palette.text.disabled },
        }),
      },
    },
    MuiTooltip: {
      styleOverrides: {
        tooltip: ({ theme }: { theme: Theme }) => ({
          borderRadius: `${componentTokens.MuiTooltip.borderRadius}px`,
          backgroundColor: theme.vars.palette.surface.tooltip.fill,
          color: theme.vars.palette.surface.tooltip.text,
          fontSize: theme.typography.caption.fontSize,
          fontWeight: brandTypography.weights.medium,
        }),
      },
    },
    MuiTypography: {
      defaultProps: {
        variantMapping: { kpi: 'p', metric: 'p', metricUnit: 'span', numericCaption: 'span', numericBody: 'span', detailLabel: 'span', tableHeading: 'span', passkeyTitle: 'h1' },
      },
    },
    MuiCssBaseline: {
      styleOverrides: {
        '*': {
          scrollbarWidth: 'thin',
          scrollbarColor: 'var(--bridge-palette-surface-scrollbarThumb) transparent',
          '&::-webkit-scrollbar': { width: 10, height: 10 },
          '&::-webkit-scrollbar-track': { background: 'transparent' },
          '&::-webkit-scrollbar-thumb': { backgroundColor: 'var(--bridge-palette-surface-scrollbarThumb)', borderRadius: 999,
            border: '2px solid transparent', backgroundClip: 'padding-box' },
          '&::-webkit-scrollbar-thumb:hover': { backgroundColor: 'var(--bridge-palette-text-secondary)' },
        },
        '@media (forced-colors: active)': {
          '*': { scrollbarColor: 'auto', scrollbarWidth: 'auto',
            '&::-webkit-scrollbar-thumb, &::-webkit-scrollbar-thumb:hover': { backgroundColor: 'ButtonText' } },
        },
        '@media (prefers-reduced-motion: reduce)': {
          '*, *::before, *::after': {
            animationDuration: '0.01ms !important',
            animationIterationCount: '1 !important',
            scrollBehavior: 'auto !important',
            transition: 'none !important',
          },
        },
      },
    },
  },
});
