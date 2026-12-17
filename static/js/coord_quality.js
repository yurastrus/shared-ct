// SPDX-License-Identifier: AGPL-3.0-only
// Coordinate quality block of the location forms (templates/_coord_quality_fields.html,
// coord_quality.py). A preset or a typed number = the point was measured on site;
// "centre of the territory" = the camera position is unknown, the server takes the
// point from ct_db.territory_centroids.
//
//   const cq = CoordQuality.attach({
//       prefix: 'new-loc', lat: '#new-loc-lat', lon: '#new-loc-lon',
//       institutionIds: () => [...],          // ids the new place belongs to
//       centroidsUrl: '/uk/camera-traps/api/territory-centroids',
//       texts: {...},                         // coord_quality_texts()
//   });
//   const q = cq.value();   // {error} | {coordinate_uncertainty_m} | {centroid_id}
//   cq.setFrom(location);   // fill from {coordinate_uncertainty_m, coordinate_category}
//   cq.reset();
(function () {
    'use strict';
    const PRESET_M = { phone: 20, gps: 10, map: 50 };
    const SPATIAL_MAX_M = 250;  // coord_quality.SPATIAL_MAX_UNCERTAINTY_M

    function attach(opts) {
        const $ = window.jQuery;
        const p = opts.prefix;
        const t = opts.texts || {};
        const $preset = $('#' + p + '-cq-preset');
        const $manual = $('#' + p + '-cq-manual');
        const $meters = $('#' + p + '-cq-meters');
        const $centroidBox = $('#' + p + '-cq-centroid');
        const $centroid = $('#' + p + '-cq-centroid-select');
        const $hint = $('#' + p + '-cq-hint');
        const $lat = $(opts.lat), $lon = $(opts.lon);
        let centroids = [];
        let loadedFor = null;
        // Editing a location that already hangs on a centroid: saving without
        // picking one again keeps its point and quality as they are.
        let keepExisting = false;

        function setCoordsLocked(locked) {
            $lat.prop('readonly', locked);
            $lon.prop('readonly', locked);
        }

        function ids() {
            const v = (opts.institutionIds && opts.institutionIds()) || [];
            return (Array.isArray(v) ? v : [v]).map(Number).filter(n => n > 0);
        }

        function fillCentroids(keepId) {
            $centroid.empty();
            if (!centroids.length) {
                $centroid.append(new Option(t.noCentroids || '', ''));
                return;
            }
            $centroid.append(new Option(t.choose || '', ''));
            centroids.forEach(c => {
                const label = `${c.name} (${t.radius || 'r'} ${Math.round(c.uncertainty_m / 100) / 10} ${t.km || 'km'})`;
                $centroid.append(new Option(label, String(c.id)));
            });
            if (keepId && centroids.some(c => String(c.id) === String(keepId))) {
                $centroid.val(String(keepId));
            }
        }

        function loadCentroids(keepId) {
            const list = ids();
            if (!list.length) {
                centroids = []; loadedFor = null;
                $centroid.empty().append(new Option(t.chooseInstitution || '', ''));
                return $.Deferred().resolve().promise();
            }
            const key = list.slice().sort().join(',');
            if (key === loadedFor) { fillCentroids(keepId); return $.Deferred().resolve().promise(); }
            $centroid.empty().append(new Option(t.loading || '…', ''));
            const qs = list.map(i => 'institution_id=' + encodeURIComponent(i)).join('&');
            return $.getJSON(opts.centroidsUrl + '?' + qs)
                .done(d => { centroids = (d && d.centroids) || []; loadedFor = key; fillCentroids(keepId); })
                .fail(() => { centroids = []; loadedFor = null; fillCentroids(); });
        }

        function applyCentroid() {
            const c = centroids.find(x => String(x.id) === String($centroid.val()));
            if (!c) { $hint.text(t.hintCentroid || ''); return; }
            $lat.val(c.latitude.toFixed(5)).trigger('change');
            $lon.val(c.longitude.toFixed(5)).trigger('change');
            $hint.text(`±${c.uncertainty_m} ${t.m || 'm'}. ` + (t.hintCentroid || ''));
        }

        function render() {
            const mode = $preset.val();
            $manual.prop('hidden', mode !== 'manual');
            $centroidBox.prop('hidden', mode !== 'centroid');
            setCoordsLocked(mode === 'centroid');
            if (mode === 'centroid') {
                loadCentroids($centroid.val()).always(applyCentroid);
            } else if (mode === 'manual') {
                $hint.text(t.hintManual || '');
            } else {
                $hint.text(t.hintExact || '');
            }
        }

        $preset.on('change', () => { keepExisting = false; render(); });
        $centroid.on('change', applyCentroid);

        function value() {
            const mode = $preset.val();
            if (mode === 'centroid') {
                const id = $centroid.val();
                if (!id && keepExisting) return {};
                if (!id) return { error: t.pickCentroid || 'centroid' };
                return { centroid_id: Number(id) };
            }
            if (mode === 'manual') {
                const raw = String($meters.val() || '').trim();
                const n = Number(raw);
                if (!raw || !Number.isInteger(n) || n < 1 || n > 500000) return { error: t.badMeters || 'meters' };
                return { coordinate_uncertainty_m: n };
            }
            return { coordinate_uncertainty_m: PRESET_M[mode] || PRESET_M.phone };
        }

        function setFrom(loc) {
            loc = loc || {};
            keepExisting = loc.coordinate_category === 'territory_centroid';
            const m = Number(loc.coordinate_uncertainty_m || 20);
            if (loc.coordinate_category === 'territory_centroid') {
                // An existing centroid location: keep its point, offer the list again.
                $preset.val('centroid');
                $manual.prop('hidden', true);
                $centroidBox.prop('hidden', false);
                setCoordsLocked(true);
                loadedFor = null;
                loadCentroids().always(() => {
                    const match = centroids.find(c =>
                        Math.abs(c.latitude - Number(loc.latitude)) < 1e-5 &&
                        Math.abs(c.longitude - Number(loc.longitude)) < 1e-5);
                    if (match) $centroid.val(String(match.id));
                    $hint.text(`±${m} ${t.m || 'm'}. ` + (t.hintCentroid || ''));
                });
                return;
            }
            const preset = Object.keys(PRESET_M).find(k => PRESET_M[k] === m);
            $preset.val(preset || 'manual');
            if (!preset) $meters.val(m);
            render();
        }

        function reset() {
            keepExisting = false;
            $preset.val('phone');
            $meters.val('');
            $centroid.val('');
            render();
        }

        render();
        return { value, setFrom, reset, refreshCentroids: () => { loadedFor = null; if ($preset.val() === 'centroid') render(); }, SPATIAL_MAX_M };
    }

    window.CoordQuality = { attach };
})();
