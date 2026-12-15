public class BankClient
{
    private readonly HttpClient _http;

    public BankClient(HttpClient http) => _http = http;

    public async Task Charge(PayRequest request)
    {
        var response = await _http.PostAsJsonAsync("/v1/charges", request);
        response.EnsureSuccessStatusCode();
    }
}
