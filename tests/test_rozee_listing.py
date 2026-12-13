import unittest

from scraper.sources.rozee import (
    _build_paginated_url,
    _extract_jid,
    _extract_listing_companies,
    _extract_listing_jobs,
    _infer_explicit_gender,
    _normalize_url,
    _page_state,
    _wait_for_listing,
)


LISTING_HTML = """
<html><body>
  <div class="job">
    <div class="jcont">
      <div class="jhead"><div class="jobt">
        <h3 class="s-18"><a href="//www.rozee.pk/EN/job/detail/1873200?utm_source=test">
          Sales Manager (Female)
        </a></h3>
        <div class="cname"><bdi>
          <span>Confidential, </span><a>Lahore</a><a>, Pakistan</a>
        </bdi></div>
      </div></div>
      <div class="jbody"><bdi>Lead the regional sales team and manage key accounts.</bdi></div>
    </div>
    <div class="jfooter">
      <span data-original-title="Posted On">Sep 07, 2026</span>
      <span data-original-title="Experience">2 Years</span>
      <span data-original-title="Salary">PKR 100K - 150K</span>
      <span class="label label-default">Sales</span>
      <span class="label label-default">CRM</span>
    </div>
  </div>
</body></html>
"""


class RozeeListingParserTests(unittest.TestCase):
    def test_company_url_comes_from_embedded_apresp_json(self):
        html = """
        <div class="job"><div class="jcont">
          <h3 class="s-18"><a href="//www.rozee.pk/recruit-ai-import-officer-jobs-1854154">Import Officer</a></h3>
          <div class="cname"><bdi><a href="javascript:;">Recruit AI, </a><a>Lahore</a></bdi></div>
        </div></div>
        <div class="job"><div class="jcont">
          <h3 class="s-18"><a href="//www.rozee.pk/EN/job/detail/1873200">Sales Manager</a></h3>
          <div class="cname"><bdi><span>Confidential, </span><a>Karachi</a></bdi></div>
        </div></div>
        <script>
        var apResp = {"response":{"jobs":{"basic":[
          {"jid":"1854154","company_id":631134,"companyLink":"company\\/recruit-ai","hideCompany":"N"},
          {"jid":"1873200","company_id":5,"companyLink":"company\\/secret-co","hideCompany":"Y"},
          {"jid":"1900001","company_id":7,"companyLink":"\\/\\/www.rozee.pk\\/company\\/mobilink-bank1","hideCompany":"N"}
        ]}},"code":200};
        </script>
        """
        self.assertEqual(
            _extract_listing_companies(html),
            {
                "1854154": {"company_url": "https://www.rozee.pk/company/recruit-ai", "company_id": "631134"},
                "1900001": {"company_url": "https://www.rozee.pk/company/mobilink-bank1", "company_id": "7"},
            },
        )
        jobs = list(_extract_listing_jobs(html).values())
        self.assertEqual(jobs[0]["company"], "Recruit AI")
        self.assertEqual(jobs[0]["company_url"], "https://www.rozee.pk/company/recruit-ai")
        self.assertEqual(jobs[1]["company"], "Confidential")
        self.assertEqual(jobs[1]["company_url"], "")

    def test_extracts_public_card_as_complete_fallback(self):
        jobs = _extract_listing_jobs(LISTING_HTML)
        self.assertEqual(len(jobs), 1)
        job = next(iter(jobs.values()))
        self.assertEqual(job["title"], "Sales Manager (Female)")
        self.assertEqual(job["company"], "Confidential")
        self.assertEqual(job["location"], "Lahore, Pakistan")
        self.assertEqual(job["posted_date"], "Sep 07, 2026")
        self.assertEqual(job["experience_required"], "2 Years")
        self.assertEqual(job["salary"], "PKR 100K - 150K")
        self.assertEqual(job["skills"], "Sales; CRM")
        self.assertEqual(job["gender_preference"], "Female")
        self.assertNotIn("utm_source", job["url"])

    def test_explicit_gender_inference_is_conservative(self):
        self.assertEqual(_infer_explicit_gender("Female applicants only"), "Female")
        self.assertEqual(_infer_explicit_gender("Male or Female candidates"), "No Preference")
        self.assertEqual(_infer_explicit_gender("Collaborative sales professional"), "Unknown")

    def test_url_helpers_cover_live_rozee_shapes(self):
        self.assertEqual(
            _build_paginated_url("https://www.rozee.pk/EN/job/jsearch/q/all/fin/41/fpn/20", 40),
            "https://www.rozee.pk/EN/job/jsearch/q/all/fin/41/fpn/40",
        )
        self.assertEqual(_extract_jid("https://www.rozee.pk/EN/job/detail/1873200"), "1873200")
        self.assertEqual(
            _normalize_url("//www.rozee.pk/EN/job/detail/1873200?utm_campaign=x&foo=y"),
            "https://www.rozee.pk/EN/job/detail/1873200?foo=y",
        )

    def test_skeleton_dom_is_not_classified_as_empty(self):
        class Driver:
            title = "Finance jobs in Pakistan - ROZEE.PK"

            def find_elements(self, _by, selector):
                return [object()] if "panel-effect" in selector else []

        driver = Driver()
        self.assertEqual(_page_state(driver), "loading")
        self.assertEqual(_wait_for_listing(driver, timeout=0), "loading")

    def test_settled_dom_without_cards_is_empty(self):
        class Driver:
            title = "No matching jobs - ROZEE.PK"

            def find_elements(self, _by, _selector):
                return []

        self.assertEqual(_wait_for_listing(Driver(), timeout=0), "empty")


    def test_skeleton_with_zero_server_jobs_is_empty_not_loading(self):
        class Driver:
            title = "All jobs in Pakistan - ROZEE.PK"
            page_source = (
                '<div class="panel-effect"></div><script>var apResp = '
                '{"response":{"cities":[{"city":"Lahore"}],"countries":[]},"code":200};</script>'
            )

            def find_elements(self, _by, selector):
                return [object()] if "panel-effect" in selector else []

        self.assertEqual(_page_state(Driver()), "no_cards")
        self.assertEqual(_wait_for_listing(Driver(), timeout=0), "empty")

    def test_rozee_host_account_link_is_not_used_as_employer(self):
        html = """
        <script>
        var apResp = {"response":{"jobs":{"basic":[
          {"jid":"1900001","company_id":1,"companyLink":"\\/\\/www.rozee.pk\\/company\\/naseeb-enterprise-inc","hideCompany":"N"},
          {"jid":"1900002","company_id":2,"companyLink":"company\\/recruit-ai","hideCompany":"N"}
        ]}},"code":200};
        </script>
        """
        self.assertEqual(list(_extract_listing_companies(html)), ["1900002"])

    def test_skeleton_with_server_jobs_is_still_loading(self):
        class Driver:
            title = "Jobs - ROZEE.PK"
            page_source = (
                '<div class="panel-effect"></div><script>var apResp = '
                '{"response":{"jobs":{"basic":[{"jid":"1"}]}},"code":200};</script>'
            )

            def find_elements(self, _by, selector):
                return [object()] if "panel-effect" in selector else []

        self.assertEqual(_page_state(Driver()), "loading")

if __name__ == "__main__":
    unittest.main()



class RozeeValueCleanupTests(unittest.TestCase):
    def test_api_zero_salary_is_blank(self):
        from scraper.sources.rozee import _parse_job_detail_api
        job = _parse_job_detail_api({"title": "x", "salary_range_from": "0", "salary_range_to": "0"})
        self.assertEqual(job["salary"], "")
        job = _parse_job_detail_api({"title": "x", "salary_range_from": "50000", "salary_range_to": "60000"})
        self.assertEqual(job["salary"], "PKR. 50,000 - 60,000 /Month")

    def test_api_job_type_slashes(self):
        from scraper.sources.rozee import _parse_job_detail_api
        job = _parse_job_detail_api({"title": "x", "type_exact": "<a>Full Time</a>/<a>Permanent</a>"})
        self.assertEqual(job["job_type"], "Full Time / Permanent")

    def test_clean_job_fields(self):
        from scraper.sources.rozee import _clean_job_fields
        job = _clean_job_fields({"salary": "PKR. 0 - 0 /Month", "job_type": "Full Time///Permanent"})
        self.assertEqual(job["salary"], "")
        self.assertEqual(job["job_type"], "Full Time / Permanent")
        job = _clean_job_fields({"job_type": "First Shift (Day)", "job_shift": ""})
        self.assertEqual(job["job_type"], "")
        self.assertEqual(job["job_shift"], "First Shift (Day)")
        job = _clean_job_fields({"salary": "PKR. 40,000 - 50,000 /Month", "job_type": "Contract"})
        self.assertEqual(job["salary"], "PKR. 40,000 - 50,000 /Month")
        self.assertEqual(job["job_type"], "Contract")
