namespace ShippingService;

public class CarrierClient
{
    private readonly HttpClient _http;

    public CarrierClient(HttpClient http) => _http = http;

    public async Task Book(int orderId)
    {
        var response = await _http.PostAsJsonAsync("/bookings", new { orderId });
        response.EnsureSuccessStatusCode();
    }
}
