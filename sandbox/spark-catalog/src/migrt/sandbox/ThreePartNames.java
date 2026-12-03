package migrt.sandbox;

import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.regex.Pattern;

import org.apache.spark.sql.SparkSession;
import org.apache.spark.sql.catalyst.analysis.NoSuchNamespaceException;
import org.apache.spark.sql.catalyst.analysis.NoSuchTableException;
import org.apache.spark.sql.catalyst.analysis.NamespaceAlreadyExistsException;
import org.apache.spark.sql.catalyst.analysis.NonEmptyNamespaceException;
import org.apache.spark.sql.catalyst.analysis.TableAlreadyExistsException;
import org.apache.spark.sql.connector.catalog.CatalogPlugin;
import org.apache.spark.sql.connector.catalog.Column;
import org.apache.spark.sql.connector.catalog.Identifier;
import org.apache.spark.sql.connector.catalog.NamespaceChange;
import org.apache.spark.sql.connector.catalog.SupportsNamespaces;
import org.apache.spark.sql.connector.catalog.Table;
import org.apache.spark.sql.connector.catalog.TableCatalog;
import org.apache.spark.sql.connector.catalog.TableChange;
import org.apache.spark.sql.connector.expressions.Transform;
import org.apache.spark.sql.util.CaseInsensitiveStringMap;

/**
 * Unity Catalog's three-part names in the sandbox's local Spark (ADR 0028).
 *
 * <p>Generated code reads and writes tables as {@code catalog.schema.table}, as Databricks names them. Local Spark has
 * one catalog, {@code spark_catalog}, whose Delta tables take a one-part schema. This catalog, registered once per
 * Unity Catalog catalog name ({@code spark.sql.catalog.<name> = migrt.sandbox.ThreePartNames}), serves
 * {@code <name>.<schema>.<table>} as a Delta table of the session catalog, in a schema of its own for each catalog and
 * schema, each part encoded as the session catalog's names allow, so that no two names meet. It changes names only:
 * every table is the session catalog's own Delta table, read and written by Delta itself. An error Spark raises names a
 * table by its encoded name, which is the name itself unless it holds a character other than a letter, a digit or _.
 */
public final class ThreePartNames implements TableCatalog, SupportsNamespaces {
    private static final String PREFIX = "uc_";
    private static final String ENCODED = "_x";
    private static final Pattern PLAIN = Pattern.compile("[a-z0-9_]+");
    private String name;

    @Override
    public void initialize(String name, CaseInsensitiveStringMap options) {
        this.name = name;
    }

    @Override
    public String name() {
        return name;
    }

    private static CatalogPlugin session() {
        org.apache.spark.sql.classic.SparkSession spark =
            (org.apache.spark.sql.classic.SparkSession) SparkSession.active();
        return spark.sessionState().catalogManager().catalog("spark_catalog");
    }

    private static TableCatalog tables() {
        return (TableCatalog) session();
    }

    private static SupportsNamespaces namespaces() {
        return (SupportsNamespaces) session();
    }

    /**
     * A name part as the session catalog takes it: letters, digits and underscores only. A part that is already such a
     * name, and does not start with {@code _x}, stays as it is; any other is {@code _x} and the hex of its UTF-8 bytes.
     * Two different parts never give the same name.
     */
    static String encode(String part) {
        String lower = part.toLowerCase(Locale.ROOT);
        if (PLAIN.matcher(lower).matches() && !lower.startsWith(ENCODED)) {
            return lower;
        }
        StringBuilder out = new StringBuilder(ENCODED);
        for (byte b : lower.getBytes(StandardCharsets.UTF_8)) {
            out.append(String.format("%02x", b & 0xff));
        }
        return out.toString();
    }

    static String decode(String encoded) {
        if (!encoded.startsWith(ENCODED)) {
            return encoded;
        }
        String hex = encoded.substring(ENCODED.length());
        byte[] bytes = new byte[hex.length() / 2];
        for (int i = 0; i < bytes.length; i++) {
            bytes[i] = (byte) Integer.parseInt(hex.substring(2 * i, 2 * i + 2), 16);
        }
        return new String(bytes, StandardCharsets.UTF_8);
    }

    /** The session catalog's schemas for this catalog: uc_, the length of the encoded catalog name, _, that name, _. */
    private String schemaPrefix() {
        String catalog = encode(name);
        return PREFIX + catalog.length() + "_" + catalog + "_";
    }

    private String[] inner(String[] namespace) {
        if (namespace.length != 1) {
            throw new IllegalArgumentException("A Unity Catalog name has one schema between the catalog and the table: "
                + name + "." + String.join(".", namespace));
        }
        return new String[] {schemaPrefix() + encode(namespace[0])};
    }

    private Identifier inner(Identifier ident) {
        return Identifier.of(inner(ident.namespace()), encode(ident.name()));
    }

    private String[] outer(String[] namespace) {
        return new String[] {decode(namespace[0].substring(schemaPrefix().length()))};
    }

    private boolean mine(String[] namespace) {
        return namespace.length == 1 && namespace[0].startsWith(schemaPrefix());
    }

    // ------------------------------------------------------------------ tables

    @Override
    public Identifier[] listTables(String[] namespace) throws NoSuchNamespaceException {
        Identifier[] found = tables().listTables(inner(namespace));
        return Arrays.stream(found).map(i -> Identifier.of(namespace, decode(i.name()))).toArray(Identifier[]::new);
    }

    @Override
    public Table loadTable(Identifier ident) throws NoSuchTableException {
        return tables().loadTable(inner(ident));
    }

    @Override
    public void invalidateTable(Identifier ident) {
        tables().invalidateTable(inner(ident));
    }

    @Override
    public boolean tableExists(Identifier ident) {
        return tables().tableExists(inner(ident));
    }

    @Override
    public Table createTable(Identifier ident, Column[] columns, Transform[] partitions, Map<String, String> properties)
            throws TableAlreadyExistsException, NoSuchNamespaceException {
        return tables().createTable(inner(ident), columns, partitions, properties);
    }

    @Override
    @SuppressWarnings("deprecation")
    public Table createTable(Identifier ident, org.apache.spark.sql.types.StructType schema, Transform[] partitions,
                             Map<String, String> properties)
            throws TableAlreadyExistsException, NoSuchNamespaceException {
        return tables().createTable(inner(ident), schema, partitions, properties);
    }

    @Override
    public Table alterTable(Identifier ident, TableChange... changes) throws NoSuchTableException {
        return tables().alterTable(inner(ident), changes);
    }

    @Override
    public boolean dropTable(Identifier ident) {
        return tables().dropTable(inner(ident));
    }

    @Override
    public boolean purgeTable(Identifier ident) {
        return tables().purgeTable(inner(ident));
    }

    @Override
    public void renameTable(Identifier oldIdent, Identifier newIdent)
            throws NoSuchTableException, TableAlreadyExistsException {
        tables().renameTable(inner(oldIdent), inner(newIdent));
    }

    // ------------------------------------------------------------------ schemas

    @Override
    public String[][] listNamespaces() throws NoSuchNamespaceException {
        List<String[]> found = new ArrayList<>();
        for (String[] ns : namespaces().listNamespaces()) {
            if (mine(ns)) {
                found.add(outer(ns));
            }
        }
        return found.toArray(new String[0][]);
    }

    @Override
    public String[][] listNamespaces(String[] namespace) throws NoSuchNamespaceException {
        if (namespace.length == 0) {
            return listNamespaces();
        }
        if (!namespaceExists(namespace)) {
            throw new NoSuchNamespaceException(namespace);
        }
        return new String[0][];
    }

    @Override
    public boolean namespaceExists(String[] namespace) {
        return namespace.length == 1 && namespaces().namespaceExists(inner(namespace));
    }

    @Override
    public Map<String, String> loadNamespaceMetadata(String[] namespace) throws NoSuchNamespaceException {
        return namespaces().loadNamespaceMetadata(inner(namespace));
    }

    @Override
    public void createNamespace(String[] namespace, Map<String, String> metadata)
            throws NamespaceAlreadyExistsException {
        namespaces().createNamespace(inner(namespace), metadata);
    }

    @Override
    public void alterNamespace(String[] namespace, NamespaceChange... changes) throws NoSuchNamespaceException {
        namespaces().alterNamespace(inner(namespace), changes);
    }

    @Override
    public boolean dropNamespace(String[] namespace, boolean cascade)
            throws NoSuchNamespaceException, NonEmptyNamespaceException {
        return namespaces().dropNamespace(inner(namespace), cascade);
    }
}
