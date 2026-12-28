/**
 * app-eudr.js
 *
 * EUDR-specific helpers: pure cost estimate + EUDR usage dashboard loader.
 *
 * Exposes: window.CanopexEudr
 *
 * Contract:
 *   init(deps)                    — wire apiFetch / getApiReady / getAccount
 *   computeCostEstimate(n, prof)  → string label for the UI
 *   loadUsage()                   → Promise<void>  — fetch + render /api/eudr/usage
 */
(function () {
  'use strict';

  var _apiFetch = null;
  var _getApiReady = null;
  var _getAccount = null;
  var _onVerificationChange = null;
  var _billingSnapshot = null;
  var _periodRefreshTimer = null;
  var _usageGeneration = 0;

  function init(deps) {
    _apiFetch    = deps.apiFetch    || _apiFetch;
    _getApiReady = deps.getApiReady || _getApiReady;
    _getAccount  = deps.getAccount  || _getAccount;
    _onVerificationChange = deps.onVerificationChange || _onVerificationChange;
    // Keep backward compatibility for existing consumers (e.g. cost estimate).
    window.eudrBillingData = function () {
      if (!_billingSnapshot || !_billingSnapshot.usage_verified) return null;
      if (Date.parse(_billingSnapshot.period_end) > Date.now()) return _billingSnapshot;
      setBillingSnapshot(null);
      return null;
    };
    if (document.addEventListener) {
      document.addEventListener('visibilitychange', function () {
        if (document.visibilityState === 'visible' && _getAccount && _getAccount()) loadUsage();
      });
    }
    if (window.addEventListener) {
      window.addEventListener('focus', function () {
        if (_getAccount && _getAccount()) loadUsage();
      });
    }
  }

  function setBillingSnapshot(snapshot) {
    if (!snapshot && _periodRefreshTimer !== null) {
      clearTimeout(_periodRefreshTimer);
      _periodRefreshTimer = null;
    }
    _billingSnapshot = snapshot;
    if (_onVerificationChange) {
      try {
        _onVerificationChange();
      } catch (e) {
        console.warn('EUDR preflight refresh error:', e);
      }
    }
  }

  function setHeroParcels(quotaUsed, quotaAllowance, periodUsed, overage, billing) {
    var labelEl = document.getElementById('eudr-parcels-label');
    var parcelsEl = document.getElementById('eudr-parcels-used');
    var parcelsNoteEl = document.getElementById('eudr-parcels-note');
    if (!parcelsEl || !parcelsNoteEl) return;

    if (!billing || billing.billing_mode !== 'free_pilot') {
      if (labelEl) labelEl.textContent = 'Pilot usage';
      parcelsEl.textContent = '—';
      parcelsNoteEl.textContent = 'Billing status unavailable';
      return;
    }

    if (labelEl) labelEl.textContent = 'Org quota used';
    parcelsEl.textContent = quotaUsed + ' / ' + quotaAllowance;
    parcelsNoteEl.textContent = overage > 0
      ? periodUsed + ' EUDR parcels · ' + overage + ' shadow-priced · no charge during pilot'
      : periodUsed + ' EUDR parcels · no charge during pilot';
  }

  function setUsageUnavailable() {
    var includedEl = document.getElementById('app-eudr-usage-included');
    var overageEl = document.getElementById('app-eudr-usage-overage');
    var spendEl = document.getElementById('app-eudr-usage-spend');
    var nextTierEl = document.getElementById('app-eudr-usage-next-tier');
    var historyListEl = document.getElementById('app-eudr-usage-history-list');
    var parcelsEl = document.getElementById('eudr-parcels-used');
    var parcelsNoteEl = document.getElementById('eudr-parcels-note');
    var planNoteEl = document.getElementById('app-hero-plan-note');

    if (includedEl) includedEl.textContent = '—';
    if (overageEl) overageEl.textContent = '—';
    if (spendEl) spendEl.textContent = '—';
    if (nextTierEl) nextTierEl.textContent = 'Usage unavailable';
    if (historyListEl) historyListEl.textContent = 'Usage unavailable right now.';
    if (parcelsEl) parcelsEl.textContent = '—';
    if (parcelsNoteEl) parcelsNoteEl.textContent = 'Usage unavailable right now.';
    if (planNoteEl) planNoteEl.textContent = 'Billing status unavailable';
  }

  function isCurrentUsageGeneration(generation) {
    return generation === _usageGeneration;
  }

  function setUsageUnavailableForGeneration(generation) {
    if (!isCurrentUsageGeneration(generation)) return;
    setBillingSnapshot(null);
    if (isCurrentUsageGeneration(generation)) setUsageUnavailable();
  }

  async function refreshBillingSnapshot(generation) {
    if (!isCurrentUsageGeneration(generation)) return null;
    setBillingSnapshot(null);
    if (!isCurrentUsageGeneration(generation)) return null;
    try {
      var billingRes = await _apiFetch('/api/eudr/billing');
      if (!isCurrentUsageGeneration(generation)) return null;
      if (!billingRes.ok) return;
      var billingSnapshot = await billingRes.json();
      if (!isCurrentUsageGeneration(generation)) return null;
      _billingSnapshot = billingSnapshot;
      return billingSnapshot;
    } catch (_err) {
      // Billing snapshot is best-effort and should not block usage rendering.
      return null;
    }
  }

  async function loadUsage() {
    var generation = ++_usageGeneration;
    try {
      if (_getApiReady) await _getApiReady();
    } catch (e) {
      setUsageUnavailableForGeneration(generation);
      return;
    }
    if (!isCurrentUsageGeneration(generation)) return;
    if (!_getAccount || !_getAccount()) {
      setUsageUnavailableForGeneration(generation);
      return;
    }

    var includedEl     = document.getElementById('app-eudr-usage-included');
    var overageEl      = document.getElementById('app-eudr-usage-overage');
    var spendEl        = document.getElementById('app-eudr-usage-spend');
    var nextTierEl     = document.getElementById('app-eudr-usage-next-tier');
    var historyListEl  = document.getElementById('app-eudr-usage-history-list');
    if (!includedEl) return; // card not present in this build

    try {
      // Billing snapshot confirms that this org is in the no-charge pilot.
      var billingSnapshot = await refreshBillingSnapshot(generation);
      if (!isCurrentUsageGeneration(generation)) return;

      var res = await _apiFetch('/api/eudr/usage');
      if (!isCurrentUsageGeneration(generation)) return;
      if (!res.ok) {
        setUsageUnavailableForGeneration(generation);
        return;
      }
      var data = await res.json();
      if (!isCurrentUsageGeneration(generation)) return;
      var cur = data.current || {};
      var periodParcelsUsed = cur.periodParcelsUsed;
      var tariffIncludedParcels = cur.includedParcels;
      var billingPeriodEnd = billingSnapshot ? Date.parse(billingSnapshot.period_end) : NaN;
      var isNoChargePilot = Boolean(
        billingSnapshot && billingSnapshot.org_id && billingSnapshot.period_start && billingSnapshot.period_end &&
        billingSnapshot.billing_mode === 'free_pilot' &&
        billingSnapshot.chargeable === false && cur.billingMode === 'free_pilot' &&
        cur.chargeable === false && cur.orgId === billingSnapshot.org_id &&
        cur.periodStart === billingSnapshot.period_start && cur.periodEnd === billingSnapshot.period_end &&
        Number.isFinite(periodParcelsUsed) && periodParcelsUsed >= 0 &&
        Number.isFinite(tariffIncludedParcels) && tariffIncludedParcels >= 0 &&
        Number.isFinite(billingPeriodEnd) && billingPeriodEnd > Date.now()
      );
      var pilotBilling = isNoChargePilot
        ? Object.assign({}, billingSnapshot, {
          period_parcels_used: periodParcelsUsed,
          included_parcels: tariffIncludedParcels,
          usage_verified: true,
        })
        : null;
      setBillingSnapshot(pilotBilling);
      if (!isCurrentUsageGeneration(generation)) return;
      if (isNoChargePilot) schedulePeriodRefresh(billingSnapshot.period_end);
      var planNoteEl = document.getElementById('app-hero-plan-note');
      if (planNoteEl) {
        planNoteEl.textContent = isNoChargePilot ? 'Free pilot · no charges' : 'Billing status unavailable';
      }

      var periodUsed = cur.periodParcelsUsed || 0;
      var included   = cur.includedParcels   || 0;
      var quotaAllowance = cur.quotaAllowance != null ? cur.quotaAllowance : included;
      var quotaUsed = cur.quotaUsed != null ? cur.quotaUsed : periodUsed;
      var overage = cur.overageParcels || 0;
      if (includedEl) includedEl.textContent = quotaUsed + ' / ' + quotaAllowance;
      if (overageEl)  overageEl.textContent  = overage + ' parcels';
      if (spendEl) {
        var spend = cur.estimatedSpendGbp;
        spendEl.textContent = isNoChargePilot && spend != null
          ? ('£' + spend.toFixed(2) + ' · shadow only')
          : '—';
      }
      if (nextTierEl) {
        if (cur.nextTierThreshold) {
          var msg = cur.parcelsToNextTier + ' until next tier this billing period (£' + cur.nextTierRateGbp + '/parcel)';
          nextTierEl.textContent = msg;
          if (cur.within20PercentOfNextTier) nextTierEl.style.fontWeight = '600';
        } else {
          nextTierEl.textContent = 'Maximum tier reached';
        }
      }

      setHeroParcels(quotaUsed, quotaAllowance, periodUsed, overage, pilotBilling);

      if (historyListEl && data.history && data.history.length) {
        var html = '<div class="app-usage-history-list">';
        data.history.forEach(function(m) {
          html += '<div class="app-usage-row">' +
            '<strong>' + (m.month || '') + '</strong>' +
            '<span>' + (m.runs || 0) + ' runs</span>' +
            '<span>' + (m.parcels || 0) + ' parcels</span>' +
            (m.overageRuns ? '<span class="app-warning-text">' + m.overageRuns + ' overage</span>' : '') +
            '</div>';
        });
        html += '</div>';
        historyListEl.innerHTML = html;
      } else if (historyListEl) {
        historyListEl.textContent = 'No usage history yet.';
      }
    } catch (e) {
      if (!isCurrentUsageGeneration(generation)) return;
      console.warn('EUDR usage load error:', e);
      setUsageUnavailableForGeneration(generation);
    }
  }

  function schedulePeriodRefresh(periodEnd) {
    if (typeof setTimeout !== 'function') return;
    if (_periodRefreshTimer !== null) clearTimeout(_periodRefreshTimer);
    var periodEndMs = Date.parse(periodEnd);
    if (!Number.isFinite(periodEndMs) || periodEndMs <= Date.now()) return;
    var delay = Math.min(periodEndMs - Date.now() + 1, 2147483647);
    _periodRefreshTimer = setTimeout(function () {
      _periodRefreshTimer = null;
      return loadUsage();
    }, delay);
  }

  function formatCurrencyGbp(amount) {
    var fixed = Math.max(Number(amount) || 0, 0).toFixed(2);
    if (fixed.endsWith('.00')) return '£' + fixed.slice(0, -3);
    return '£' + fixed;
  }

  function eudrTierRateForUsage(periodParcelsUsed) {
    if (periodParcelsUsed >= 500) return 1.80;
    if (periodParcelsUsed >= 100) return 2.50;
    return 3.00;
  }

  function estimateTieredEudrOverage(overageParcels, periodUsageBeforeOverage) {
    if (overageParcels <= 0) {
      return {
        total: 0,
        rateLabel: '',
      };
    }
    var baseBandCount = Math.max(Math.min(100 - periodUsageBeforeOverage, overageParcels), 0);
    var midBandStart = periodUsageBeforeOverage + baseBandCount;
    var midBandCount = Math.max(Math.min(500 - midBandStart, overageParcels - baseBandCount), 0);
    var topBandCount = Math.max(overageParcels - baseBandCount - midBandCount, 0);
    var overageTotal = (baseBandCount * 3.00)
      + (midBandCount * 2.50)
      + (topBandCount * 1.80);

    var firstRate = eudrTierRateForUsage(periodUsageBeforeOverage);
    var lastRate = eudrTierRateForUsage(periodUsageBeforeOverage + overageParcels - 1);
    var singleRate = firstRate === lastRate;
    if (singleRate) {
      return {
        total: overageTotal,
        rateLabel: formatCurrencyGbp(firstRate) + '/parcel',
      };
    }

    return {
      total: overageTotal,
      rateLabel: formatCurrencyGbp(overageTotal / overageParcels) + ' avg/parcel',
    };
  }

  /**
   * Compute a human-readable cost/quota label for a pending EUDR submission.
   *
   * Returns '—' when:
   *   - the active profile does not enable parcel cost estimates
   *   - billing data is not yet loaded
   *   - billing data is unavailable or lacks required fields
   *
   * @param {number} parcelCount - number of parcels the user intends to submit
   * @param {object} profile - active app profile (from CanopexAppProfiles.resolveActiveProfile())
   * @param {object|null} [billingSnapshot] - optional EUDR billing snapshot from /api/eudr/billing.
   *   Falls back to window.eudrBillingData() when not supplied. Expected fields:
  *   - billing_mode {string}
   *   - period_parcels_used {number}
   *   - included_parcels {number}
   * @returns {string}
   */
  function computeCostEstimate(parcelCount, profile, billingSnapshot) {
    if (!profile || !profile.enableParcelCostEstimate || !parcelCount) return '—';
    var billing = billingSnapshot || (typeof window.eudrBillingData === 'function' ? window.eudrBillingData() : null);
    if (!billing) return '—';
    var billingPeriodEnd = Date.parse(billing.period_end);

    if (
      billing.billing_mode !== 'free_pilot' ||
      billing.chargeable !== false ||
      billing.usage_verified !== true ||
      !Number.isFinite(billing.period_parcels_used) ||
      billing.period_parcels_used < 0 ||
      !Number.isFinite(billing.included_parcels) ||
      billing.included_parcels < 0 ||
      !Number.isFinite(billingPeriodEnd) ||
      billingPeriodEnd <= Date.now()
    ) return '—';

    var used = billing.period_parcels_used;
    var included = billing.included_parcels;
    var remainingIncluded = Math.max(included - used, 0);
    if (parcelCount <= remainingIncluded) {
      return 'Within proposed ' + included + '-parcel tariff inclusion · excludes proposed £49 monthly base · no charge during pilot; organisation quota still applies';
    }

    var overageParcels = parcelCount - remainingIncluded;
    var periodUsageBeforeOverage = Math.max(used, included);
    var estimate = estimateTieredEudrOverage(overageParcels, periodUsageBeforeOverage);
    return formatCurrencyGbp(estimate.total) + ' shadow overage (' + overageParcels + ' × ' + estimate.rateLabel + ') · excludes proposed £49 monthly base · no charge during pilot; organisation quota still applies';
  }

  window.CanopexEudr = {
    init: init,
    computeCostEstimate: computeCostEstimate,
    loadUsage: loadUsage,
  };
})();
