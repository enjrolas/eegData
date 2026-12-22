import json

from django.contrib import admin, messages
from django.http import HttpResponseRedirect
from django.urls import reverse
from django.utils.html import format_html, format_html_join
from django.utils.safestring import mark_safe

from Analysis.labels import IMAGES, WINDOW_TEXT, PEAK_SEARCH_MS
from Analysis.runner import job_status, queue_analysis
from Analysis.summary import load_summary, status_of
from .models import Subject, Tag, Trial

admin.site.site_header = "EEG Data"
admin.site.site_title = "EEG Data admin"
admin.site.index_title = "Trials, subjects & analyses"


def status_badge(trial, summary=None):
    cls, label = status_of(trial, summary)
    return format_html('<span class="eeg-badge eeg-{}">{}</span>', cls, label)


@admin.register(Subject)
class SubjectAdmin(admin.ModelAdmin):
    list_display = ("subjectId", "dateCreated", "trial_count")
    search_fields = ("subjectId", "notes")

    @admin.display(description="Trials")
    def trial_count(self, obj):
        return obj.trial_set.count()


@admin.register(Tag)
class TagAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "category", "automatic", "trial_count", "description")
    list_filter = ("category", "automatic")
    search_fields = ("name", "slug", "description")
    prepopulated_fields = {"slug": ("name",)}

    @admin.display(description="Trials")
    def trial_count(self, obj):
        return obj.trials.count()


def progress_bar(pk):
    """Info bar pinned to the top of the trial page while its analysis runs in the
    background: estimated finish time and a countdown, from /analysis/<pk>/status.
    Reloads the page when the analysis is done."""
    return format_html('''
<div class="eeg-jobbar" id="eeg-jobbar" role="status" aria-live="polite" data-url="{}">
  <span class="eeg-spin" aria-hidden="true"></span>
  <span class="eeg-jobtext">Analysis of trial #{} is running in the background…</span>
  <button type="button" class="eeg-jobclose" aria-label="Hide">×</button>
  <span class="eeg-jobtrack"><span class="eeg-jobfill"></span></span>
</div>
<script>
(function () {{
  var bar = document.getElementById("eeg-jobbar");
  if (!bar || bar.dataset.on) return;
  bar.dataset.on = "1";
  document.body.appendChild(bar);              // out of the fieldset, pinned to the viewport
  var text = bar.querySelector(".eeg-jobtext"), fill = bar.querySelector(".eeg-jobfill");
  var pk = {}, job = null, skew = 0, done = false, dirty = false;
  var form = document.querySelector("#content-main form");
  if (form) {{ form.addEventListener("input", function () {{ dirty = true; }});
              form.addEventListener("change", function () {{ dirty = true; }}); }}
  bar.querySelector(".eeg-jobclose").onclick = function () {{ bar.classList.add("eeg-hidden"); }};
  function clock(t) {{
    return new Date(t * 1000).toLocaleTimeString([], {{hour: "numeric", minute: "2-digit", second: "2-digit"}});
  }}
  function dur(s) {{
    s = Math.max(Math.round(s), 0);
    return s < 90 ? s + " s" : Math.round(s / 60) + " min";
  }}
  function render() {{
    if (!job || done) return;
    var now = Date.now() / 1000 - skew, left = job.eta - now;
    if (job.state === "queued") {{
      text.textContent = "Trial #" + pk + ": analysis queued behind another one — expected done around "
        + clock(job.eta + skew) + " (about " + dur(left) + ").";
      fill.style.width = "0%";
      bar.classList.add("eeg-queued");
    }} else {{
      bar.classList.remove("eeg-queued");
      var frac = Math.min((now - job.started_at) / job.est_s, 1);
      if (left > 0) {{
        text.textContent = "Analysing trial #" + pk + " — expected done around " + clock(job.eta + skew)
          + " (about " + dur(left) + " left).";
      }} else {{
        text.textContent = "Analysing trial #" + pk + " — taking a little longer than expected"
          + " (estimate was " + dur(job.est_s) + "); results will appear here when it finishes.";
      }}
      fill.style.width = Math.round(Math.min(frac, 0.97) * 100) + "%";
    }}
  }}
  function poll() {{
    fetch(bar.dataset.url, {{cache: "no-store"}}).then(function (r) {{ return r.json(); }})
      .then(function (d) {{
        if (d.active) {{
          job = d; skew = Date.now() / 1000 - d.now; render();
          setTimeout(poll, 3000);
        }} else {{
          done = true;
          bar.classList.remove("eeg-queued", "eeg-hidden");
          bar.classList.add(d.error ? "eeg-failed" : "eeg-finished");
          fill.style.width = "100%";
          text.textContent = d.error ? "Analysis of trial #" + pk + " failed — loading the error…"
                                     : "Analysis of trial #" + pk + " is complete (" + d.status + ") — loading the results…";
          if (dirty) {{                       // don't throw away edits in progress
            text.textContent = text.textContent.replace(/ — loading.*$/, " — ");
            var a = document.createElement("a");
            a.href = window.location.href; a.textContent = "reload to see it (unsaved changes will be lost)";
            text.appendChild(a);
          }} else {{
            setTimeout(function () {{ window.location.reload(); }}, 1500);
          }}
        }}
      }})
      .catch(function () {{ setTimeout(poll, 6000); }});
  }}
  setInterval(render, 1000);
  poll();
}})();
</script>''', "/analysis/%d/status" % pk, pk, pk)


def tag_chips(trial):
    return format_html_join(" ", '<span class="eeg-tag eeg-tag-{}" title="{}">{}</span>',
                            ((t.category, t.description, t.name) for t in trial.tags.all()))


@admin.register(Trial)
class TrialAdmin(admin.ModelAdmin):
    list_display = ("id", "subject", "trialTimestamp", "has_edf", "analysis_status",
                    "rp_latency", "sync_pulses", "best_result", "tag_list", "report_link")
    list_display_links = ("id", "trialTimestamp")
    list_filter = ("tags", "analysisError", "analysisStarted", "subject", "dataset")
    filter_horizontal = ("tags",)
    search_fields = ("id", "subject__subjectId", "trialTimestamp")
    list_per_page = 50
    actions = ["rerun_analysis"]
    readonly_fields = ("analysis_results", "timestamp")
    fieldsets = (
        ("Analysis results", {"fields": ("analysis_results",)}),
        ("Tags", {"fields": ("tags",),
                  "description": "Automatic tags are refreshed by every analysis run; tags you "
                                 "add by hand are kept."}),
        ("Data files", {
            "fields": ("edfFile", "layFile", "statFile", "EDFStartTime"),
            "description": "Uploading a new EDF file starts the analysis in the background when "
                           "you save; a bar at the top of the page shows when it should be done, "
                           "and the results appear here when it is.",
        }),
        ("Trial", {"fields": ("subject", "dataset", "trialTimestamp", "timestamp",
                              "javascriptVersion", "trialStyle", "delayBetweenImages",
                              "scrambleRatio", "totalImages")}),
        ("Calibration", {"classes": ("collapse",),
                         "fields": ("calibrationFlashes", "calibrationPeriod",
                                    "calibrationTimestamps", "trialStartMillis")}),
        ("Recorded data (JSON)", {"classes": ("collapse",),
                                  "fields": ("trialData", "recognitionPresses")}),
        ("Analysis files & flags", {"classes": ("collapse",),
                                    "fields": ("analysisStarted", "analysisError",
                                               "periStimulusAverage",
                                               "filteredPeriStimulusAverage",
                                               "filteredPeriPromptStimulusAverage",
                                               "periNonStimulusAverage", "syncProof",
                                               "clearVsScrambled", "differenceWave",
                                               "keypressLockedAverage", "alignmentCheck",
                                               "imageSyncPulses", "rpLatencyMs",
                                               "rpLatencyCiLowMs", "rpLatencyCiHighMs",
                                               "rpLatencyChannel", "analysisData",
                                               "analysisReport", "analysisOutput")}),
    )

    # --- changelist columns -------------------------------------------------
    @admin.display(description="EDF", boolean=True)
    def has_edf(self, obj):
        return bool(obj.edfFile)

    @admin.display(description="Analysis")
    def analysis_status(self, obj):
        return status_badge(obj)

    @admin.display(description="Best channel (RP %s)" % WINDOW_TEXT)
    def best_result(self, obj):
        s = load_summary(obj)
        if not s or not s.get("best_channel"):
            return "—"
        txt = "%s %+.1f µV, p=%.3f" % (s["best_channel"], s["best_mean_uv"], s["best_p"])
        return format_html("<b>{}</b>", txt) if s["best_p"] < 0.05 else txt

    @admin.display(description="Image sync pulses")
    def sync_pulses(self, obj):
        if obj.imageSyncPulses is None:
            return "—"
        n = obj.totalImages
        try:
            d = json.loads(obj.trialData)["data"]
            n = sum(1 for k in d if k.isdigit())
        except (ValueError, KeyError, TypeError):
            pass
        return "%d / %s" % (obj.imageSyncPulses, n)

    @admin.display(description="RP latency", ordering="rpLatencyMs")
    def rp_latency(self, obj):
        if obj.rpLatencyMs is None:
            return "—"
        return format_html("<b>{} ms</b> <small>({}–{}, {})</small>", "%.0f" % obj.rpLatencyMs,
                           "%.0f" % obj.rpLatencyCiLowMs, "%.0f" % obj.rpLatencyCiHighMs,
                           obj.rpLatencyChannel)

    @admin.display(description="Tags")
    def tag_list(self, obj):
        return tag_chips(obj) or "—"

    def get_queryset(self, request):
        return super().get_queryset(request).prefetch_related("tags")

    @admin.display(description="Report")
    def report_link(self, obj):
        if not obj.analysisReport:
            return "—"
        return format_html('<a class="eeg-pdf" href="{}" target="_blank">PDF</a>',
                           obj.analysisReport.url)

    # --- results panel on the change page -----------------------------------
    @admin.display(description="")
    def analysis_results(self, obj):
        if not obj.pk:
            return "Save the trial with an EDF file to run the analysis."
        if not obj.edfFile:
            return "No EDF file attached yet. Upload one below and save to run the analysis."
        s = load_summary(obj)
        parts = []
        if job_status(obj.pk):
            parts.append(progress_bar(obj.pk))
        parts.append(format_html('<div class="eeg-results"><div class="eeg-head">{}', status_badge(obj, s)))
        if obj.analysisReport:
            parts.append(format_html(' <a class="eeg-pdf" href="{}" target="_blank">Download PDF report</a>',
                                     obj.analysisReport.url))
        parts.append(format_html(' <a href="{}" target="_blank">EDF viewer</a>',
                                 "/edfviewer/%d" % obj.pk))
        parts.append(mark_safe("</div>"))
        chips = tag_chips(obj)
        if chips:
            parts.append(format_html('<p class="eeg-tags">{}</p>', chips))
        if obj.analysisError:
            parts.append(format_html('<pre class="eeg-log eeg-log-error">{}</pre>', obj.analysisOutput))
        elif s and "n_images" in s:
            parts.append(format_html(
                "<p class='eeg-meta'>{} images ({} clear, {} scrambled) • {} keypresses • "
                "alignment: {}</p>",
                s.get("n_images", "?"), s.get("n_clear", "?"), s.get("n_scrambled", "?"),
                s.get("n_presses", "?"), s.get("alignment_detail", s.get("alignment", "?"))))
        if s and not obj.analysisError:
            for w in s.get("warnings", []):
                parts.append(format_html('<p class="eeg-warning">⚠ {}</p>', w))
            if s.get("stats"):
                rows = format_html_join("", "<tr class='{}'><td>{}</td><td>{} / {}</td><td>{} µV</td>"
                                            "<td>{}</td><td>{} µV @ {} ms</td></tr>",
                                        (("eeg-sig" if v["p"] < 0.05 else "", c,
                                          v["n_clear"], v["n_scr"], "%+.2f" % v["mean"],
                                          "%.3f" % v["p"], "%+.1f" % v["peak_uv"],
                                          "%.0f" % v["peak_ms"])
                                         for c, v in s["stats"].items()))
                parts.append(format_html(
                    "<table class='eeg-table'><thead><tr><th>Channel</th><th>Epochs clear / "
                    "scrambled</th><th>Mean diff. {}</th><th>p</th><th>Largest difference "
                    "{}–{} ms</th></tr></thead><tbody>{}</tbody></table>",
                    WINDOW_TEXT, PEAK_SEARCH_MS[0], PEAK_SEARCH_MS[1], rows))
        if not obj.analysisError:
            imgs = []
            for _name, field, title, note in IMAGES:
                f = getattr(obj, field)
                if f:
                    imgs.append(format_html(
                        '<figure><figcaption><b>{}</b> <span>{}</span></figcaption>'
                        '<a href="{}" target="_blank"><img src="{}" alt="{}"></a></figure>',
                        title, note, f.url, f.url, title))
            if imgs:
                parts.append(format_html('<div class="eeg-figs">{}</div>', mark_safe("".join(imgs))))
            if obj.analysisOutput:
                parts.append(format_html('<details><summary>Analysis log</summary>'
                                         '<pre class="eeg-log">{}</pre></details>', obj.analysisOutput))
        parts.append(mark_safe("</div>"))
        return mark_safe("".join(str(p) for p in parts))

    # --- automatic processing on upload --------------------------------------
    def save_related(self, request, form, formsets, change):
        # after the form's tags are written, so the analysis' automatic tags win
        super().save_related(request, form, formsets, change)
        obj = form.instance
        if "edfFile" in form.changed_data and obj.edfFile:
            self._analyse(request, obj)

    def _analyse(self, request, obj):
        """Queue the analysis in the background; the page's info bar tracks it."""
        request._eeg_analysed = True
        return queue_analysis(obj.pk, obj.edfFile.path)

    def response_change(self, request, obj):
        # after an upload, stay on the trial so the results/errors are visible
        if getattr(request, "_eeg_analysed", False) and "_addanother" not in request.POST:
            return HttpResponseRedirect(reverse("admin:Trial_trial_change", args=(obj.pk,)))
        return super().response_change(request, obj)

    def response_add(self, request, obj, post_url_continue=None):
        if getattr(request, "_eeg_analysed", False) and "_addanother" not in request.POST:
            return HttpResponseRedirect(reverse("admin:Trial_trial_change", args=(obj.pk,)))
        return super().response_add(request, obj, post_url_continue)

    @admin.action(description="Re-run analysis (new images + PDF; old files are kept)")
    def rerun_analysis(self, request, queryset):
        queued, last = [], None
        for trial in queryset.order_by("pk"):
            if trial.edfFile:
                last = self._analyse(request, trial)
                queued.append("#%d" % trial.pk)
            else:
                messages.warning(request, "Trial #%d has no EDF file — skipped." % trial.pk)
        if queued:
            mins = max((last["eta"] - last["now"]) / 60.0, 0.1)
            messages.info(request, "Analysis queued for %s; they run one at a time in the "
                                   "background, all done in about %s. The Analysis column shows "
                                   "progress (reload the page)."
                          % (", ".join(queued), "%.0f min" % mins if mins >= 1.5
                             else "%.0f s" % (mins * 60)))
