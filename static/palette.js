/* Points the Tailwind shades this site uses at CSS variables.
 *
 * The fallback in each var() is Tailwind's own value, so with nothing else
 * loaded every page looks exactly as it would without this file. dark.css
 * sets the variables, which turns every bg-white and text-slate-600 in the
 * templates dark at once, with no dark: twin on any of them.
 *
 * A shade missing from here stays light in dark mode; tests/test_dark_mode.py
 * fails when a template uses one.
 */
(function () {
  var shades = {
    slate: {
      50: "248 250 252", 100: "241 245 249", 200: "226 232 240",
      300: "203 213 225", 400: "148 163 184", 500: "100 116 139",
      600: "71 85 105", 700: "51 65 85", 800: "30 41 59", 900: "15 23 42"
    },
    amber: {
      50: "255 251 235", 100: "254 243 199", 200: "253 230 138",
      600: "217 119 6", 700: "180 83 9", 800: "146 64 14", 900: "120 53 15"
    },
    red: {
      50: "254 242 242", 100: "254 226 226", 200: "254 202 202",
      300: "252 165 165", 600: "220 38 38", 700: "185 28 28",
      800: "153 27 27", 900: "127 29 29"
    },
    emerald: {
      50: "236 253 245", 100: "209 250 229", 200: "167 243 208",
      800: "6 95 70", 900: "6 78 59"
    },
    sky: {
      50: "240 249 255", 200: "186 230 253", 800: "7 89 133", 900: "12 74 110"
    },
    rose: { 100: "255 228 230", 800: "159 18 57" }
  };

  var colors = { white: "rgb(var(--white, 255 255 255) / <alpha-value>)" };
  Object.keys(shades).forEach(function (hue) {
    colors[hue] = {};
    Object.keys(shades[hue]).forEach(function (shade) {
      colors[hue][shade] =
        "rgb(var(--" + hue + "-" + shade + ", " + shades[hue][shade] + ") / <alpha-value>)";
    });
  });

  tailwind.config = { theme: { extend: { colors: colors } } };
})();
