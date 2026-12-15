# Roslyn second opinion for .NET findings (ADR-0026). The sandbox runs it with no network, as a non-root user.
FROM mcr.microsoft.com/dotnet/sdk:8.0 AS build
WORKDIR /src
COPY roslyn-analyzer.csproj .
RUN dotnet restore
COPY Program.cs .
RUN dotnet publish -c Release -o /app --no-restore

FROM mcr.microsoft.com/dotnet/runtime:8.0
COPY --from=build /app /opt/roslyn-analyzer
USER 10001
WORKDIR /work
