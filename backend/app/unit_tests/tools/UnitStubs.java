import com.sun.source.tree.BlockTree;
import com.sun.source.tree.ClassTree;
import com.sun.source.tree.CompilationUnitTree;
import com.sun.source.tree.ExpressionStatementTree;
import com.sun.source.tree.ExpressionTree;
import com.sun.source.tree.IdentifierTree;
import com.sun.source.tree.LiteralTree;
import com.sun.source.tree.MemberSelectTree;
import com.sun.source.tree.MethodInvocationTree;
import com.sun.source.tree.MethodTree;
import com.sun.source.tree.NewClassTree;
import com.sun.source.tree.PrimitiveTypeTree;
import com.sun.source.tree.StatementTree;
import com.sun.source.tree.Tree;
import com.sun.source.tree.UnaryTree;
import com.sun.source.tree.VariableTree;
import com.sun.source.util.JavacTask;
import com.sun.source.util.SourcePositions;
import com.sun.source.util.Trees;

import javax.tools.JavaCompiler;
import javax.tools.JavaFileObject;
import javax.tools.StandardJavaFileManager;
import javax.tools.ToolProvider;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/**
 * Trusted tool: stubs of Java sources for the author of a repository's unit tests.
 *
 * <p>{@code java UnitStubs.java <file list> <report>}: each file of the list (paths
 * relative to the working directory) becomes the same source with every method and
 * constructor body replaced by a throw (a constructor keeps its explicit {@code super(...)}
 * or {@code this(...)} call), every initializer block removed and every field initializer
 * that is not a literal replaced by its type's default value. Declarations, annotations,
 * signatures and Javadoc stay as written. The report is JSON:
 * {@code {"stubs": {path: text}, "errors": [message, ...]}}.
 */
public final class UnitStubs {
    private static final String THROW = "throw new UnsupportedOperationException(\"stub\");";

    private record Edit(long start, long end, String text) {}

    private UnitStubs() {}

    public static void main(String[] args) throws IOException {
        List<String> files = Files.readAllLines(Path.of(args[0]), StandardCharsets.UTF_8)
                .stream().filter(line -> !line.isBlank()).toList();
        Map<String, String> stubs = new LinkedHashMap<>();
        List<String> errors = new ArrayList<>();
        JavaCompiler compiler = ToolProvider.getSystemJavaCompiler();
        try (StandardJavaFileManager manager =
                     compiler.getStandardFileManager(null, null, StandardCharsets.UTF_8)) {
            for (String name : files) {
                try {
                    stubs.put(name, stub(compiler, manager, Path.of(name)));
                } catch (RuntimeException | IOException exception) {
                    errors.add(name + ": " + exception);
                }
            }
        }
        StringBuilder report = new StringBuilder("{\"stubs\": {");
        String separator = "";
        for (Map.Entry<String, String> entry : stubs.entrySet()) {
            report.append(separator).append(json(entry.getKey())).append(": ")
                    .append(json(entry.getValue()));
            separator = ", ";
        }
        report.append("}, \"errors\": [");
        separator = "";
        for (String error : errors) {
            report.append(separator).append(json(error));
            separator = ", ";
        }
        report.append("]}");
        Files.writeString(Path.of(args[1]), report, StandardCharsets.UTF_8);
    }

    static String stub(JavaCompiler compiler, StandardJavaFileManager manager, Path file)
            throws IOException {
        String source = Files.readString(file, StandardCharsets.UTF_8);
        Iterable<? extends JavaFileObject> units = manager.getJavaFileObjects(file);
        List<String> errors = new ArrayList<>();
        JavacTask task = (JavacTask) compiler.getTask(null, manager, diagnostic -> {
            if (diagnostic.getKind() == javax.tools.Diagnostic.Kind.ERROR) {
                errors.add(diagnostic.getMessage(null));
            }
        }, List.of("-proc:none"), null, units);
        SourcePositions positions = Trees.instance(task).getSourcePositions();
        List<Edit> edits = new ArrayList<>();
        for (CompilationUnitTree unit : task.parse()) {
            if (!errors.isEmpty()) {
                throw new IllegalArgumentException("does not parse: " + errors.get(0));
            }
            for (Tree declaration : unit.getTypeDecls()) {
                if (declaration instanceof ClassTree type) {
                    stubClass(unit, positions, source, type, edits);
                }
            }
        }
        edits.sort(Comparator.comparingLong(Edit::start).reversed());
        StringBuilder result = new StringBuilder(source);
        for (Edit edit : edits) {
            result.replace((int) edit.start(), (int) edit.end(), edit.text());
        }
        return result.toString();
    }

    private static void stubClass(CompilationUnitTree unit, SourcePositions positions,
                                  String source, ClassTree type, List<Edit> edits) {
        for (Tree member : type.getMembers()) {
            switch (member) {
                case MethodTree method when method.getBody() != null ->
                        edits.add(new Edit(start(unit, positions, method.getBody()),
                                end(unit, positions, method.getBody()),
                                "{ " + delegation(unit, positions, source, method) + THROW + " }"));
                case BlockTree block -> edits.add(new Edit(start(unit, positions, block),
                        end(unit, positions, block), ""));
                case ClassTree nested -> stubClass(unit, positions, source, nested, edits);
                case VariableTree field -> stubField(unit, positions, source, type, field, edits);
                default -> { }
            }
        }
    }

    private static void stubField(CompilationUnitTree unit, SourcePositions positions,
                                  String source, ClassTree type, VariableTree field,
                                  List<Edit> edits) {
        ExpressionTree value = field.getInitializer();
        if (value == null || literal(value)) {
            return;
        }
        if (type.getKind() == Tree.Kind.ENUM && value instanceof NewClassTree constant
                && constant.getIdentifier() instanceof IdentifierTree name
                && name.getName().contentEquals(type.getSimpleName())) {
            // An enum constant: its arguments are part of the declaration; a body of its
            // own is stubbed.
            if (constant.getClassBody() != null) {
                stubClass(unit, positions, source, constant.getClassBody(), edits);
            }
            return;
        }
        edits.add(new Edit(start(unit, positions, value), end(unit, positions, value),
                defaultValue(field.getType())));
    }

    private static String delegation(CompilationUnitTree unit, SourcePositions positions,
                                     String source, MethodTree method) {
        List<? extends StatementTree> statements = method.getBody().getStatements();
        if (!method.getName().contentEquals("<init>") || statements.isEmpty()) {
            return "";
        }
        if (statements.get(0) instanceof ExpressionStatementTree statement
                && statement.getExpression() instanceof MethodInvocationTree call) {
            ExpressionTree callee = call.getMethodSelect();
            String name = callee instanceof IdentifierTree identifier
                    ? identifier.getName().toString()
                    : callee instanceof MemberSelectTree select ? select.getIdentifier().toString() : "";
            if (name.equals("super") || name.equals("this")) {
                return source.substring((int) start(unit, positions, statement),
                        (int) end(unit, positions, statement)) + " ";
            }
        }
        return "";
    }

    private static boolean literal(ExpressionTree value) {
        return value instanceof LiteralTree
                || value instanceof UnaryTree unary && unary.getExpression() instanceof LiteralTree;
    }

    private static String defaultValue(Tree type) {
        if (type instanceof PrimitiveTypeTree primitive) {
            return switch (primitive.getPrimitiveTypeKind()) {
                case BOOLEAN -> "false";
                case CHAR -> "'\\0'";
                case LONG -> "0L";
                case FLOAT -> "0F";
                case DOUBLE -> "0D";
                default -> "0";
            };
        }
        return "null";
    }

    private static long start(CompilationUnitTree unit, SourcePositions positions, Tree tree) {
        return positions.getStartPosition(unit, tree);
    }

    private static long end(CompilationUnitTree unit, SourcePositions positions, Tree tree) {
        return positions.getEndPosition(unit, tree);
    }

    private static String json(String value) {
        StringBuilder result = new StringBuilder("\"");
        for (char character : value.toCharArray()) {
            switch (character) {
                case '"' -> result.append("\\\"");
                case '\\' -> result.append("\\\\");
                case '\n' -> result.append("\\n");
                case '\r' -> result.append("\\r");
                case '\t' -> result.append("\\t");
                default -> {
                    if (character < 0x20) {
                        result.append(String.format("\\u%04x", (int) character));
                    } else {
                        result.append(character);
                    }
                }
            }
        }
        return result.append('"').toString();
    }
}
