// Second opinion on two NFR rules, using Roslyn's type information instead of syntax alone.
// Input: a folder with C# sources. Output (stdout): JSON with the places Roslyn agrees are findings.
// It needs no build and no packages of the analysed repository; unknown types stay unknown and are reported
// as "unresolved" so the caller can tell "Roslyn disagrees" from "Roslyn cannot say".
using System.Text.Json;
using System.Text.RegularExpressions;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.CSharp;
using Microsoft.CodeAnalysis.CSharp.Syntax;

if (args.Length != 1 || !Directory.Exists(args[0]))
{
    Console.Error.WriteLine("usage: roslyn-analyzer <folder>");
    return 2;
}

var root = Path.GetFullPath(args[0]);
var options = new CSharpParseOptions(LanguageVersion.Latest);
var trees = Directory.EnumerateFiles(root, "*.cs", SearchOption.AllDirectories)
    .Select(p => CSharpSyntaxTree.ParseText(File.ReadAllText(p), options, Path.GetRelativePath(root, p).Replace('\\', '/')))
    .ToList();

// SDK-style projects import these namespaces implicitly.
const string ImplicitUsings = """
    global using System; global using System.Collections.Generic; global using System.IO; global using System.Linq;
    global using System.Net.Http; global using System.Threading; global using System.Threading.Tasks;
    """;
var references = ((string)AppContext.GetData("TRUSTED_PLATFORM_ASSEMBLIES")!)
    .Split(Path.PathSeparator).Select(p => MetadataReference.CreateFromFile(p));

// One compilation per project folder: two projects may define the same type names.
var findings = new List<Finding>();
var checkedPlaces = new List<Finding>();
foreach (var project in trees.GroupBy(t => ProjectOf(t.FilePath)))
{
    var all = project.Append(CSharpSyntaxTree.ParseText(ImplicitUsings, options, "ImplicitUsings.g.cs"));
    var compilation = CSharpCompilation.Create("analysis", all, references, new CSharpCompilationOptions(OutputKind.ConsoleApplication));
    foreach (var tree in project)
    {
        var model = compilation.GetSemanticModel(tree);
        foreach (var node in tree.GetRoot().DescendantNodes())
        {
            if (node is CatchClauseSyntax clause) CheckCatch(tree, model, clause);
            if (node is InvocationExpressionSyntax call) CheckClient(tree, model, compilation, call);
        }
    }
}

Console.WriteLine(JsonSerializer.Serialize(
    new { findings, @checked = checkedPlaces },
    new JsonSerializerOptions { PropertyNamingPolicy = JsonNamingPolicy.CamelCase }));
return 0;

string ProjectOf(string file)
{
    for (var folder = Path.GetDirectoryName(file); folder is not null; folder = Path.GetDirectoryName(folder))
    {
        if (Directory.EnumerateFiles(Path.Combine(root, folder), "*.csproj").Any()) return folder;
        if (folder.Length == 0) break;
    }
    return "";
}

void Record(string rule, SyntaxTree tree, SyntaxNode at, bool isFinding)
{
    var place = new Finding(rule, tree.FilePath, tree.GetLineSpan(at.Span).StartLinePosition.Line + 1);
    checkedPlaces.Add(place);
    if (isFinding) findings.Add(place);
}

// STAB-NET-006: a handler for System.Exception that neither throws, uses the exception, nor calls a logger.
void CheckCatch(SyntaxTree tree, SemanticModel model, CatchClauseSyntax clause)
{
    if (clause.Declaration is { } declaration)
    {
        var type = model.GetTypeInfo(declaration.Type).Type;
        if (type is null or IErrorTypeSymbol) return; // cannot say
        if (type.ToDisplayString() != "System.Exception") { Record("STAB-NET-006", tree, clause, false); return; }
    }
    var variable = clause.Declaration is { Identifier.ValueText.Length: > 0 } named ? model.GetDeclaredSymbol(named) : null;
    var body = clause.Block.DescendantNodes().ToList();
    var throws = body.Any(n => n is ThrowStatementSyntax or ThrowExpressionSyntax);
    var used = variable is not null && body.OfType<IdentifierNameSyntax>()
        .Any(i => SymbolEqualityComparer.Default.Equals(model.GetSymbolInfo(i).Symbol, variable));
    var logs = body.OfType<InvocationExpressionSyntax>()
        .Any(i => Regex.IsMatch(i.Expression.ToString(), "log|warn|track|capture|report|trace", RegexOptions.IgnoreCase));
    Record("STAB-NET-006", tree, clause, !(throws || used || logs));
}

// STAB-NET-001: AddHttpClient<T> or WebRequest.Create with no finite timeout in the registration, the typed client
// or the calling method.
void CheckClient(SyntaxTree tree, SemanticModel model, Compilation compilation, InvocationExpressionSyntax call)
{
    if (call.Expression is not MemberAccessExpressionSyntax access) return;
    var name = access.Name.Identifier.ValueText;
    IEnumerable<SyntaxNode> scopes;
    if (name == "AddHttpClient")
    {
        var chain = call.AncestorsAndSelf().TakeWhile(n => n is not StatementSyntax).Last();
        scopes = [chain];
        if (chain.ToString().Contains("AddStandardResilienceHandler")) { Record("STAB-NET-001", tree, access.Name, false); return; }
        if (access.Name is GenericNameSyntax generic
            && model.GetTypeInfo(generic.TypeArgumentList.Arguments.Last()).Type is INamedTypeSymbol { TypeKind: TypeKind.Class } typed)
        {
            scopes = scopes.Concat(typed.DeclaringSyntaxReferences.SelectMany(r => r.GetSyntax().DescendantNodes().OfType<ConstructorDeclarationSyntax>()));
        }
    }
    else if (name is "Create" or "CreateHttp"
        && TargetType(model, call) is "System.Net.WebRequest" or "System.Net.HttpWebRequest")
    {
        scopes = [call.Ancestors().OfType<BaseMethodDeclarationSyntax>().FirstOrDefault() ?? (SyntaxNode)call];
    }
    else return;

    var limited = scopes.SelectMany(s => s.DescendantNodes().OfType<AssignmentExpressionSyntax>())
        .Where(a => a.Left is MemberAccessExpressionSyntax { Name.Identifier.ValueText: "Timeout" })
        .Any(a => !Regex.IsMatch(a.Right.ToString(), @"InfiniteTimeSpan|\bInfinite\b"));
    Record("STAB-NET-001", tree, access.Name, !limited);
}

// An argument of an unknown type (a missing package) leaves the overload open; the candidates still name the class.
string? TargetType(SemanticModel model, InvocationExpressionSyntax call)
{
    var info = model.GetSymbolInfo(call);
    return (info.Symbol ?? info.CandidateSymbols.FirstOrDefault())?.ContainingType?.ToDisplayString();
}

internal sealed record Finding(string Rule, string File, int Line);
