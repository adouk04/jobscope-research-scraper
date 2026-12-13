import unittest

from scraper.company_scraper import _about_url, _extract_company_profile


class CompanyProfileTests(unittest.TestCase):
    def test_extracts_ready_company_profile(self):
        class Driver:
            title = "Example Company - ROZEE.PK"
            page_source = """
                <ul class="comp-info">
                  <li><span>No. of Employees</span><span>51-100</span></li>
                  <li><span>No. of Offices</span><span>3</span></li>
                  <li><span>Operating Since</span><span>2012</span></li>
                </ul>
            """

            def get(self, _url):
                return None

        data, status = _extract_company_profile(Driver(), "https://example.test/company")
        self.assertEqual(status, "enriched")
        self.assertEqual(data["company_size"], "51-100")
        self.assertEqual(data["company_offices"], "3")
        self.assertEqual(data["company_since"], "2012")


    def test_extracts_labels_from_about_tab_and_ignores_footer(self):
        visited = []

        class Driver:
            title = "Systems Limited - ROZEE.PK"
            page_source = """
                <div class="about">
                  <div><h6>Industry</h6><p>BPO</p></div>
                  <div><h6>No. of Employees</h6><p>301-600</p></div>
                  <div><h6>Operating Since</h6><p>1997</p></div>
                  <div><h6>Website:</h6><a href="http://www.systemsltd.com">http://www.systemsltd.com</a></div>
                </div>
                <footer><h4>Jobs By Industry</h4><a>Banking</a></footer>
            """

            def get(self, url):
                visited.append(url)

        data, status = _extract_company_profile(Driver(), "https://www.rozee.pk/company/systems-limited")
        self.assertEqual(visited, ["https://www.rozee.pk/company/systems-limited/about"])
        self.assertEqual(status, "enriched")
        self.assertEqual(data, {
            "company_industry": "BPO",
            "company_size": "301-600",
            "company_since": "1997",
            "company_website": "http://www.systemsltd.com",
        })

    def test_empty_profile_is_no_data(self):
        class Driver:
            title = "K-Electric - ROZEE.PK"
            page_source = "<h1>K-Electric</h1><h6>Industry</h6><footer><a>Home</a></footer>"

            def get(self, _url):
                return None

        data, status = _extract_company_profile(Driver(), "https://www.rozee.pk/company/k-electric")
        self.assertEqual(status, "no_data")

    def test_extracts_abbox_sibling_layout(self):
        class Driver:
            title = "Mobilink Bank - About Us"
            current_url = "https://www.rozee.pk/company/mobilink-bank1/about"
            page_source = """
                <div class="abBox mt20">
                  <div class="abt pull-left"><div>Industry</div></div>
                  <div class="bt pull-left"><div><a href="//www.rozee.pk/industry/banking">Banking/Financial Services</a></div></div>
                  <div class="abt pull-left"><div>No. of Offices</div></div>
                  <div class="bt pull-left"><div>20+</div></div>
                  <div class="abt pull-left"><div>No. of Employees</div></div>
                  <div class="bt pull-left"><div>1001-1500</div></div>
                  <div class="abt pull-left"><div>Website</div></div>
                  <div class="bt pull-left"><div><a href="http://www.mobilinkbank.com/">http://www.mobilinkbank.com/</a></div></div>
                </div>
            """

            def get(self, _url):
                return None

        data, status = _extract_company_profile(Driver(), "https://www.rozee.pk/company/mobilink-bank1")
        self.assertEqual(status, "enriched")
        self.assertEqual(data, {
            "company_industry": "Banking/Financial Services",
            "company_offices": "20+",
            "company_size": "1001-1500",
            "company_website": "http://www.mobilinkbank.com/",
        })

    def test_404_and_redirect_are_not_found(self):
        class Missing:
            title = "Page you are looking for does not exist"
            page_source = "<h1>404</h1>"

            def get(self, _url):
                return None

        class Redirected:
            title = "Jobs in Pakistan - ROZEE.PK"
            current_url = "https://www.rozee.pk/"
            page_source = "<label>Industry</label><select><option>Select</option></select>"

            def get(self, _url):
                return None

        for driver in (Missing(), Redirected()):
            self.assertEqual(_extract_company_profile(driver, "https://www.rozee.pk/company/x"), ({}, "not_found"))

    def test_about_url_is_idempotent(self):
        self.assertEqual(_about_url("https://www.rozee.pk/company/x/"), "https://www.rozee.pk/company/x/about")
        self.assertEqual(_about_url("https://www.rozee.pk/company/x/about"), "https://www.rozee.pk/company/x/about")

    def test_about_url_repairs_doubled_host(self):
        self.assertEqual(
            _about_url("https://www.rozee.pk//www.rozee.pk/company/agay-barho"),
            "https://www.rozee.pk/company/agay-barho/about",
        )

if __name__ == "__main__":
    unittest.main()
