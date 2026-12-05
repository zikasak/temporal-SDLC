// Trusted tool: stubs of JavaScript and TypeScript sources for the author of a repository's
// unit tests.
//
//   node unit-stubs.mjs <file list> <report>
//
// Each file of the list (paths relative to the working directory) becomes the same source
// with every function, method, accessor and constructor body replaced (a constructor keeps
// its `super(...)` call), every top-level statement that does something rather than
// declares removed, and every initializer that is not a literal, a name, a function, a
// class or an object or array of those replaced. Imports, exports, types, signatures,
// decorators and comments stay as written. TypeScript stubs return `undefined as any`, so
// tests still type-check against them. The report is JSON:
// {"stubs": {path: text}, "errors": [message, ...]}. TypeScript is the agent image's copy
// (TYPESCRIPT names another).
import { readFileSync, writeFileSync } from 'node:fs';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const ts = require(process.env.TYPESCRIPT || '/opt/eslint/node_modules/typescript');

const JS = /\.(m|c)?jsx?$/;

function scriptKind(name) {
  if (name.endsWith('.tsx')) return ts.ScriptKind.TSX;
  if (name.endsWith('.jsx')) return ts.ScriptKind.JSX;
  if (JS.test(name)) return ts.ScriptKind.JS;
  return ts.ScriptKind.TS;
}

function unwrap(node) {
  while (node && (ts.isParenthesizedExpression(node) || ts.isAsExpression(node)
      || ts.isSatisfiesExpression(node) || ts.isTypeAssertionExpression(node))) {
    node = node.expression;
  }
  return node;
}

function declarative(node) {
  node = unwrap(node);
  if (!node) return true;
  switch (node.kind) {
    case ts.SyntaxKind.StringLiteral:
    case ts.SyntaxKind.NumericLiteral:
    case ts.SyntaxKind.BigIntLiteral:
    case ts.SyntaxKind.NoSubstitutionTemplateLiteral:
    case ts.SyntaxKind.TrueKeyword:
    case ts.SyntaxKind.FalseKeyword:
    case ts.SyntaxKind.NullKeyword:
    case ts.SyntaxKind.Identifier:
    case ts.SyntaxKind.PropertyAccessExpression:
    case ts.SyntaxKind.RegularExpressionLiteral:
      return true;
    case ts.SyntaxKind.PrefixUnaryExpression:
      return declarative(node.operand);
    default:
      return false;
  }
}

function structural(node) {
  node = unwrap(node);
  return Boolean(node) && (ts.isFunctionExpression(node) || ts.isArrowFunction(node)
    || ts.isClassExpression(node) || ts.isObjectLiteralExpression(node)
    || ts.isArrayLiteralExpression(node));
}

export function stub(name, text) {
  const source = ts.createSourceFile(name, text, ts.ScriptTarget.Latest, true, scriptKind(name));
  if (source.parseDiagnostics && source.parseDiagnostics.length) {
    throw new Error(`does not parse: ${ts.flattenDiagnosticMessageText(
      source.parseDiagnostics[0].messageText, ' ')}`);
  }
  const script = JS.test(name);
  const value = script ? 'undefined' : '(undefined as any)';
  const edits = [];
  const replace = (node, replacement) => edits.push([node.getStart(source), node.getEnd(), replacement]);

  function initializer(node) {
    if (!node || declarative(node)) return;
    if (structural(node)) {
      visit(node);
      return;
    }
    replace(node, value);
  }

  function body(node) {
    if (!node.body) return;
    if (!ts.isBlock(node.body)) {
      // A concise arrow body.
      replace(node.body, value);
      return;
    }
    let delegation = '';
    if (ts.isConstructorDeclaration(node)) {
      const first = node.body.statements[0];
      if (first && ts.isExpressionStatement(first) && ts.isCallExpression(first.expression)
          && first.expression.expression.kind === ts.SyntaxKind.SuperKeyword) {
        delegation = `${first.getText(source)} `;
      }
    }
    const returns = ts.isConstructorDeclaration(node) || ts.isSetAccessorDeclaration(node)
      ? '' : `return ${value}; `;
    replace(node.body, `{ ${delegation}${returns}}`);
  }

  function visit(node) {
    if (ts.isFunctionLike(node) && 'body' in node) {
      // Default values of parameters are part of the signature.
      body(node);
      return;
    }
    if (ts.isClassStaticBlockDeclaration(node)) {
      replace(node, '');
      return;
    }
    if (ts.isVariableDeclaration(node) || ts.isPropertyDeclaration(node)
        || ts.isPropertyAssignment(node)) {
      initializer(node.initializer);
      return;
    }
    if (ts.isExportAssignment(node)) {
      initializer(node.expression);
      return;
    }
    if (ts.isEnumDeclaration(node) || ts.isTypeAliasDeclaration(node)
        || ts.isInterfaceDeclaration(node) || ts.isModuleDeclaration(node)
        && !node.body) {
      return;
    }
    ts.forEachChild(node, visit);
  }

  for (const statement of source.statements) {
    if (ts.isImportDeclaration(statement) || ts.isImportEqualsDeclaration(statement)
        || ts.isExportDeclaration(statement)) {
      continue;
    }
    if (ts.isFunctionDeclaration(statement) || ts.isClassDeclaration(statement)
        || ts.isVariableStatement(statement) || ts.isExportAssignment(statement)
        || ts.isEnumDeclaration(statement) || ts.isTypeAliasDeclaration(statement)
        || ts.isInterfaceDeclaration(statement) || ts.isModuleDeclaration(statement)) {
      visit(statement);
      continue;
    }
    // Anything the module does rather than declares.
    replace(statement, '');
  }
  edits.sort((first, second) => second[0] - first[0]);
  let result = text;
  for (const [start, end, replacement] of edits) {
    result = result.slice(0, start) + replacement + result.slice(end);
  }
  return result;
}

function main([list, report]) {
  const stubs = {};
  const errors = [];
  for (const name of readFileSync(list, 'utf8').split('\n').filter(Boolean)) {
    try {
      stubs[name] = stub(name, readFileSync(name, 'utf8'));
    } catch (error) {
      errors.push(`${name}: ${error.message}`);
    }
  }
  writeFileSync(report, JSON.stringify({ stubs, errors }));
}

if (process.argv[1] && import.meta.url.endsWith(process.argv[1].split('/').pop())) {
  main(process.argv.slice(2));
}
