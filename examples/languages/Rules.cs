namespace Demo;

public static class Rules
{
    public static int Remaining(int health, int damage) =>
        health > damage ? health - damage : 0;
}
