/** The scopes of a token as small code chips. */
export default function ScopeChips({ scopes }: { scopes: string[] }) {
  return (
    <span className="inline-flex flex-wrap gap-1">
      {scopes.map((scope) => (
        <code
          key={scope}
          className="bg-slate-100 dark:bg-slate-700 text-slate-700 dark:text-slate-300 px-1.5 py-0.5 rounded text-xs"
        >
          {scope}
        </code>
      ))}
    </span>
  );
}
