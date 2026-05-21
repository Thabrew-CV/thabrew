/*
 * Control-center equity chart — a real, interactive trading chart.
 *
 * Renders any element marked `data-cc-equity` with TradingView's
 * lightweight-charts: an equity area curve, a dashed "your $X start"
 * baseline that scales with the data, trade markers (↑/↓ = bets opened by
 * direction, ● = bets closed, green win / red loss), a crosshair readout,
 * 1D/1W/1M/3M/All range filters that re-query /cc/equity.json, and a
 * full-screen toggle so it can be watched large.
 *
 * Themeing comes from data-* attributes so the cyan desktop and amber
 * mobile control centers share this one file. Canvas can't read CSS vars,
 * so colours are passed as literal hex / rgb strings.
 */
(function () {
  "use strict";

  function fmtMoney(v) {
    return "$" + Number(v).toLocaleString(undefined, {
      minimumFractionDigits: 2, maximumFractionDigits: 2,
    });
  }

  function init(el) {
    if (!el || typeof LightweightCharts === "undefined") return;

    var initial;
    try {
      var raw = document.getElementById(el.dataset.json);
      initial = JSON.parse(raw.textContent);
    } catch (e) {
      return;
    }

    var mode = el.dataset.mode || "live";
    var start = parseFloat(el.dataset.start || "0");
    var ACC = el.dataset.acc || "#00ffff";
    var ACC_RGB = el.dataset.accRgb || "0, 255, 255";
    var readoutEl = el.dataset.readout
      ? document.getElementById(el.dataset.readout)
      : null;

    var chart = LightweightCharts.createChart(el, {
      autoSize: true,            // fills the container (width AND height)
      layout: {
        background: { type: "solid", color: "rgba(0,0,0,0)" },
        textColor: "#9fb6d0",
        fontFamily: "inherit",
      },
      grid: {
        vertLines: { color: "rgba(255,255,255,0.04)" },
        horzLines: { color: "rgba(255,255,255,0.05)" },
      },
      rightPriceScale: { borderColor: "rgba(255,255,255,0.10)" },
      timeScale: {
        borderColor: "rgba(255,255,255,0.10)",
        timeVisible: true,
        secondsVisible: false,
      },
      crosshair: { mode: 1 },
      localization: { priceFormatter: fmtMoney },
      handleScroll: true,
      handleScale: true,
    });

    var area = chart.addAreaSeries({
      lineColor: ACC,
      topColor: "rgba(" + ACC_RGB + ", 0.50)",
      bottomColor: "rgba(" + ACC_RGB + ", 0.02)",
      lineWidth: 2,
      priceLineVisible: false,
      lastValueVisible: true,
    });
    // The "your $X start" baseline as its own dashed series so it joins the
    // price-scale autoscale (a price-line wouldn't) and is always visible.
    var base = chart.addLineSeries({
      color: "rgba(160, 182, 208, 0.55)",
      lineWidth: 1,
      lineStyle: 2,
      priceLineVisible: false,
      lastValueVisible: false,
      crosshairMarkerVisible: false,
    });

    function render(data) {
      var pts = (data && data.points) || [];
      area.setData(pts);
      area.setMarkers((data && data.markers) || []);
      if (pts.length >= 2 && data && data.start) {
        base.setData([
          { time: pts[0].time, value: data.start },
          { time: pts[pts.length - 1].time, value: data.start },
        ]);
      } else {
        base.setData([]);
      }
      chart.timeScale().fitContent();
    }
    render(initial);

    if (readoutEl) {
      chart.subscribeCrosshairMove(function (param) {
        var pd = param && param.seriesData && param.seriesData.get(area);
        if (!param.time || !pd) { readoutEl.textContent = ""; return; }
        var v = pd.value;
        var d = new Date(param.time * 1000);
        var delta = v - start;
        var sign = delta >= 0 ? "+" : "-";
        readoutEl.textContent =
          d.toLocaleDateString(undefined, { month: "short", day: "numeric" }) +
          " " +
          d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" }) +
          "  ·  " + fmtMoney(v) +
          "  (" + sign + fmtMoney(Math.abs(delta)).slice(1) + " vs start)";
      });
    }

    // Range filters: re-query the server for finer resolution per window.
    var btnSel = el.dataset.rangeBtns;
    if (btnSel) {
      var btns = document.querySelectorAll(btnSel);
      Array.prototype.forEach.call(btns, function (b) {
        b.addEventListener("click", function () {
          Array.prototype.forEach.call(btns, function (x) {
            x.classList.remove("on");
          });
          b.classList.add("on");
          var r = b.dataset.range || "all";
          fetch("/cc/equity.json?mode=" + encodeURIComponent(mode) +
                "&range=" + encodeURIComponent(r))
            .then(function (res) { return res.json(); })
            .then(function (d) { render(d); })
            .catch(function () { /* keep the last good render */ });
        });
      });
    }

    // Full-screen toggle: blow the chart wrapper up to fill the viewport so
    // it can be watched large. Esc (or the button) collapses it. autoSize
    // makes the chart fill whatever the wrapper resizes to.
    var wrap = el.dataset.wrap ? document.querySelector(el.dataset.wrap) : null;
    var expandBtn = el.dataset.expandBtn
      ? document.querySelector(el.dataset.expandBtn) : null;
    if (wrap && expandBtn) {
      var refit = function () {
        setTimeout(function () { chart.timeScale().fitContent(); }, 80);
      };
      var label = function () {
        expandBtn.textContent = wrap.classList.contains("fs")
          ? "Exit full screen" : "Full screen";
      };
      expandBtn.addEventListener("click", function () {
        var on = wrap.classList.toggle("fs");
        document.body.style.overflow = on ? "hidden" : "";
        label();
        refit();
      });
      document.addEventListener("keydown", function (e) {
        if (e.key === "Escape" && wrap.classList.contains("fs")) {
          wrap.classList.remove("fs");
          document.body.style.overflow = "";
          label();
          refit();
        }
      });
      label();
    }
  }

  function boot() {
    var els = document.querySelectorAll("[data-cc-equity]");
    Array.prototype.forEach.call(els, init);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
